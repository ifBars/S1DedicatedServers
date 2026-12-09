"""Turn game archive updates into actionable mod-compatibility investigations.

The watcher replays archive revisions after a checked-in baseline. For every
revision it parses the stripped declarations of each changed game file, diffs
them member by member, and cross-references the result with a static index of
how the mod uses game types: Harmony patch targets, reflection lookups,
``___field`` injections, type aliases, namespace imports and member names.

The output is a triage report ("what in the mod probably needs to change"),
published as a GitHub issue per revision. It never executes archive code and
never claims compatibility: stripped Mono declarations say nothing about method
bodies, assets or IL2CPP behaviour, and the usage index is heuristic.
"""

import bisect
from collections import Counter
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / '.github/archive-watch.json'

# GitHub rejects issue bodies above 65536 characters; leave headroom.
ISSUE_BODY_LIMIT = 60000
STEP_SUMMARY_LIMIT = 900000
MAX_SIGNATURE = 240
MAX_LINKED_FILES = 8

VERSION_SUBJECT = re.compile(r'Auto-update for version ([0-9A-Za-z. -]+)')
REVISION = re.compile(r'[0-9a-f]{7,40}')

SEVERITIES = ('breaking', 'review', 'info')
SEVERITY_TITLE = {
    'breaking': '🔴 Likely needs mod changes',
    'review': '🟠 Needs review',
    'info': '🟡 Referenced by the mod, low risk',
}
SEVERITY_HELP = {
    'breaking': 'A member the mod patches, reflects on or references directly was removed or '
                'changed, an overload added to it makes a name-only Harmony target or reflection '
                'lookup ambiguous, or a type the mod uses no longer exists.',
    'review': 'A type the mod patches changed elsewhere, or a changed member shares its name '
              'with a string or member access in a file that uses the type.',
    'info': 'A type the mod references changed, but none of the changes touch members the '
            'mod is known to use.',
}

# Usage kinds that tie a specific member to a specific game type.
KIND_TEXT = {
    'harmony': 'Harmony patch target',
    'reflection': 'reflection lookup',
    'field-injection': 'Harmony `___field` injection',
    'direct': 'direct reference',
}
STRONG_KINDS = tuple(KIND_TEXT)
# Usage kinds that resolve a member by name alone, so a new overload makes them ambiguous.
NAME_LOOKUP_KINDS = ('harmony', 'reflection')


def run(*args, cwd=None, data=None):
    return subprocess.run(args, cwd=cwd, input=data, text=True, encoding='utf-8', check=True,
                          capture_output=True, timeout=120).stdout.strip()


def marker(repository, branch, revision):
    return f"<!-- s1ds-archive-watch:{repository}:{branch}:{revision} -->"


# --------------------------------------------------------------------------------------
# Declaration parsing (stripped C# stubs: one member per statement, no method bodies)
# --------------------------------------------------------------------------------------

_BLOCK_COMMENT = re.compile(r'/\*.*?\*/', re.S)
_LINE_COMMENT = re.compile(r'(?m)^\s*//.*$')
_DIRECTIVE = re.compile(r'(?m)^\s*#.*$')
_ATTRIBUTE = re.compile(r'(^|[{;}])(\s*)\[(?:[^\[\]"]|"[^"]*"|\[[^\[\]]*\])*\]', re.M)
_TYPE_DECL = re.compile(r'\b(class|struct|interface|enum|record)\s+(\w+)')
_GENERIC_ARGS = re.compile(r'<[^<>]*>')
_ARITY = re.compile(r'<,*>')


def _strip_noise(source):
    text = _BLOCK_COMMENT.sub('', source)
    text = _LINE_COMMENT.sub('', text)
    text = _DIRECTIVE.sub('', text)
    previous = None
    while previous != text:
        previous = text
        text = _ATTRIBUTE.sub(r'\1\2', text)
    return text


def _normalize(text):
    return ' '.join(text.split())


def _skip_literal(text, start):
    quote = text[start]
    verbatim = quote == '"' and start > 0 and text[start - 1] == '@'
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '\\' and not verbatim:
            index += 2
            continue
        if char == quote:
            if verbatim and index + 1 < len(text) and text[index + 1] == quote:
                index += 2
                continue
            return index + 1
        index += 1
    return index


def _matching_brace(text, start):
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char in '"\'':
            index = _skip_literal(text, index)
            continue
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return index


def _arity_suffix(head, start):
    """Return ``<>``/``<,>``... for the type parameter list starting at ``head[start:]``."""
    rest = head[start:].lstrip()
    if not rest.startswith('<'):
        return ''
    depth, count = 0, 1
    for char in rest:
        if char == '<':
            depth += 1
        elif char == '>':
            depth -= 1
            if depth == 0:
                break
        elif char == ',' and depth == 1:
            count += 1
    return '<' + ',' * (count - 1) + '>'


def member_name(signature):
    """Return the identifier a normalized member declaration declares."""
    cut = len(signature)
    for char in '{=':
        position = signature.find(char)
        if position != -1:
            cut = min(cut, position)
    paren = signature.find('(')
    if 'this[' in signature[:cut if paren == -1 else min(cut, paren)]:
        return 'this[]'
    operator = re.search(r'\boperator\s*([^\s(]+)', signature)
    if operator and (paren == -1 or operator.start() < paren):
        return f'operator {operator.group(1)}'
    prefix = signature[:paren] if paren != -1 and paren < cut else signature[:cut]
    previous = None
    while previous != prefix:
        previous = prefix
        prefix = _GENERIC_ARGS.sub('', prefix)
    match = re.search(r'(\w+)\s*$', prefix)
    return match.group(1) if match else None


def parse_declarations(source, path=''):
    """Parse a stripped declaration file.

    Returns ``{full_type_name: {'kind', 'namespace', 'header', 'members', 'path'}}``
    where ``members`` maps member names to the set of their normalized signatures
    (overloads share a name). Generic types carry their arity (``Box<>``, ``Map<,>``)
    so ``Box`` and ``Box<T>`` stay distinct. Nested types are both their own entry
    and a member of their declaring type.
    """
    text = _strip_noise(source)
    types = {}
    scopes = []
    namespace = ''
    buffer = []
    index = 0

    def innermost_type():
        return scopes[-1]['name'] if scopes and scopes[-1]['kind'] == 'type' else None

    def emit(raw):
        nonlocal namespace
        statement = _normalize(raw)
        if not statement:
            return
        owner = innermost_type()
        if owner and not scopes[-1]['enum']:
            name = member_name(statement)
            if name:
                types[owner]['members'].setdefault(name, set()).add(statement)
        elif not scopes and statement.startswith('namespace '):
            namespace = statement[len('namespace '):].strip()

    while index < len(text):
        char = text[index]
        if char in '"\'':
            end = _skip_literal(text, index)
            buffer.append(text[index:end])
            index = end
            continue
        if char == ';':
            emit(''.join(buffer))
            buffer = []
        elif char == '{':
            head = _normalize(''.join(buffer))
            declaration = _TYPE_DECL.search(head)
            container = not scopes or scopes[-1]['kind'] in ('type', 'namespace')
            if head.startswith('namespace '):
                name = head[len('namespace '):].strip()
                scopes.append({'kind': 'namespace', 'previous': namespace, 'enum': False})
                namespace = f'{namespace}.{name}' if namespace else name
                buffer = []
            elif (declaration and container and '(' not in head[:declaration.start()]
                  and '=' not in head[:declaration.start()]
                  and not (scopes and scopes[-1].get('enum'))):
                parent = innermost_type()
                simple = declaration.group(2) + _arity_suffix(head, declaration.end())
                if parent:
                    full = f'{parent}.{simple}'
                    types[parent]['members'].setdefault(simple, set()).add(head)
                else:
                    full = f'{namespace}.{simple}' if namespace else simple
                types[full] = {'kind': declaration.group(1), 'namespace': namespace,
                               'header': head, 'members': {}, 'path': path}
                scopes.append({'kind': 'type', 'name': full,
                               'enum': declaration.group(1) == 'enum'})
                buffer = []
            else:
                # Property, indexer or event accessor block, or an initializer.
                end = _matching_brace(text, index)
                buffer.append(text[index:end])
                index = end
                ahead = index
                while ahead < len(text) and text[ahead].isspace():
                    ahead += 1
                if not (ahead < len(text) and text[ahead] == '='):
                    emit(''.join(buffer))
                    buffer = []
                continue
        elif char == '}':
            scope = scopes.pop() if scopes else None
            if scope and scope['kind'] == 'type' and scope['enum']:
                for value in ''.join(buffer).split(','):
                    value = _normalize(value)
                    if value:
                        name = value.split('=')[0].strip()
                        types[scope['name']]['members'][name] = {value}
            elif scope and scope['kind'] == 'namespace':
                namespace = scope['previous']
            buffer = []
        else:
            buffer.append(char)
        index += 1
    return types


@dataclass
class MemberChange:
    name: str
    change: str  # removed | added | changed
    before: list
    after: list


@dataclass
class TypeChange:
    name: str
    namespace: str
    path: str
    status: str  # added | removed | modified
    header_before: str = ''
    header_after: str = ''
    members: list = field(default_factory=list)
    previous_path: str = ''  # set when the declaration moved to another file

    @property
    def source_name(self):
        """The name as C# source spells it, without the generic arity suffix."""
        return _ARITY.sub('', self.name)

    @property
    def local_name(self):
        name = self.source_name
        if self.namespace and name.startswith(self.namespace + '.'):
            return name[len(self.namespace) + 1:]
        return name


def merge_declarations(target, declarations):
    """Add one file's ``parse_declarations`` result to a revision-wide mapping."""
    for name, declaration in declarations.items():
        existing = target.get(name)
        if existing is None:
            target[name] = declaration
            continue
        for member, signatures in declaration['members'].items():
            existing['members'].setdefault(member, set()).update(signatures)
    return target


def _member_change(member, was, now):
    if not was:
        kind = 'added'
    elif not now:
        kind = 'removed'
    elif was <= now:
        # Existing callers still bind, but a name-only lookup now matches several overloads.
        kind = 'overload added'
    else:
        kind = 'changed'
    return MemberChange(member, kind, sorted(was - now), sorted(now - was))


def diff_declarations(before, after):
    """Compare two declaration mappings keyed by full type name.

    Matching by name rather than by file means a declaration moved to another file
    is compared with itself instead of being reported as removed and added.
    """
    changes = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old is None:
            changes.append(TypeChange(name, new['namespace'], new['path'], 'added',
                                      header_after=new['header']))
            continue
        if new is None:
            changes.append(TypeChange(name, old['namespace'], old['path'], 'removed',
                                      header_before=old['header']))
            continue
        members = []
        for member in sorted(set(old['members']) | set(new['members'])):
            was, now = old['members'].get(member, set()), new['members'].get(member, set())
            if was != now:
                members.append(_member_change(member, was, now))
        if members or old['header'] != new['header']:
            moved = old['path'] if old['path'] != new['path'] else ''
            changes.append(TypeChange(name, new['namespace'], new['path'], 'modified',
                                      old['header'], new['header'], members, moved))
    return changes


# --------------------------------------------------------------------------------------
# Mod usage index
# --------------------------------------------------------------------------------------

_CODE_COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/', re.S)
_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
_HARMONY_ATTRIBUTE = re.compile(r'\bHarmonyPatch\b(?:\s*\(((?:[^()]|\([^()]*\))*)\))?')
_TYPEOF = re.compile(r'typeof\(\s*([\w.:]+)\s*\)')
_NAMEOF = re.compile(r'nameof\(\s*([\w.:]+)\.(\w+)\s*\)')
_MEMBER_ARG = re.compile(r'"(\w+)"|nameof\(\s*[\w.:]+\.(\w+)\s*\)')
_TYPED_LOOKUP = re.compile(
    r'\b\w*(?:Method|Field|Property|Getter|Setter|Event|Member|Constructor)\w*\s*\(\s*'
    r'typeof\(\s*([\w.:]+)\s*\)\s*,\s*(?:"(\w+)"|nameof\(\s*[\w.:]+\.(\w+)\s*\))')
_REFLECTED_ON_TYPEOF = re.compile(
    r'typeof\(\s*([\w.:]+)\s*\)\s*\.\s*Get(?:Method|Property|Field|Event|Member)s?\s*\(\s*'
    r'(?:"(\w+)"|nameof\(\s*[\w.:]+\.(\w+)\s*\))')
_TYPE_COLON_MEMBER = re.compile(r'"([\w.]+):(\w+)"')
_INJECTED_FIELD = re.compile(r'\b___(\w+)')
_CLASS_KEYWORD = re.compile(r'\b(?:class|struct)\s+\w+')
# The rest of an attribute list that decorates a class rather than a method.
_CLASS_ATTRIBUTE_TAIL = re.compile(
    r'[^\]]*\]\s*(?:\[[^\]]*\]\s*)*'
    r'(?:(?:public|internal|private|protected|static|sealed|abstract|partial|unsafe)\s+)*'
    r'(?=(?:class|struct)\b)')


@dataclass(frozen=True)
class ModUse:
    kind: str
    member: str
    path: str


class _ModFile:
    def __init__(self, path, source, namespace, prefix):
        self.path = path
        text = _CODE_COMMENT.sub('', source)
        self.text = text
        self.words = set(re.findall(r'\w+', text))
        self.strings = {value for value in _STRING.findall(text) if re.fullmatch(r'\w+', value)}
        self._namespace = namespace
        self._prefix = prefix
        game = rf'(?:global::)?(?:{re.escape(prefix)})?({re.escape(namespace)}(?:\.\w+)*)'
        self.aliases = {}
        for alias, target in re.findall(rf'(?m)^\s*using\s+(\w+)\s*=\s*{game}\s*;', text):
            self.aliases.setdefault(alias, set()).add(target)
        self.imports = set(re.findall(rf'(?m)^\s*using\s+{game}\s*;', text))
        self.qualified = set(re.findall(
            rf'(?<![\w.])(?:global::)?(?:{re.escape(prefix)})?({re.escape(namespace)}(?:\.\w+)+)',
            text))
        self.typed = set()
        self._collect_typed_uses()
        self._access_cache = {}

    def _patch_class(self, match, class_starts):
        """Position of the class a Harmony attribute belongs to (-1 outside any class)."""
        tail = _CLASS_ATTRIBUTE_TAIL.match(self.text, match.end())
        if tail:
            return tail.end()  # Class-level attribute: the class it decorates.
        position = bisect.bisect_right(class_starts, match.start()) - 1
        return class_starts[position] if position >= 0 else -1

    def _collect_typed_uses(self):
        class_starts = [match.start() for match in _CLASS_KEYWORD.finditer(self.text)]
        target, owner = None, None
        scopes = []  # (position, patched type token or None) per Harmony attribute
        for match in _HARMONY_ATTRIBUTE.finditer(self.text):
            patch_class = self._patch_class(match, class_starts)
            if patch_class != owner:
                # Name-only attributes inherit a target only within their own patch class.
                target, owner = None, patch_class
            arguments = match.group(1) or ''
            patched = _TYPEOF.search(arguments)
            member = _MEMBER_ARG.search(arguments[patched.end():] if patched else arguments)
            name = member and (member.group(1) or member.group(2))
            if patched:
                target = patched.group(1)
                self.typed.add((target, name, 'harmony') if name else (target, None, 'harmony'))
            elif name and target:
                self.typed.add((target, name, 'harmony'))
            elif not arguments.strip():
                target = None  # Bare [HarmonyPatch]: targets come from TargetMethods().
            scopes.append((match.start(), target, owner))
        # An injection belongs to the patch whose attribute most recently precedes it, and
        # only when both sit in the same class: Harmony injects ___fields into patch methods.
        starts = [position for position, _, _ in scopes]
        for match in _INJECTED_FIELD.finditer(self.text):
            position = bisect.bisect_right(starts, match.start()) - 1
            if position < 0:
                continue
            _, token, patch_class = scopes[position]
            enclosing = bisect.bisect_right(class_starts, match.start()) - 1
            if token and enclosing >= 0 and class_starts[enclosing] == patch_class:
                self.typed.add((token, match.group(1), 'field-injection'))
        for pattern in (_TYPED_LOOKUP, _REFLECTED_ON_TYPEOF):
            for token, literal, named in pattern.findall(self.text):
                self.typed.add((token, literal or named, 'reflection'))
        for token, name in _TYPE_COLON_MEMBER.findall(self.text):
            self.typed.add((token, name, 'reflection'))
        for token, name in _NAMEOF.findall(self.text):
            self.typed.add((token, name, 'direct'))

    def candidates(self, token):
        """Fully qualified game type names a type token in this file may denote."""
        token = token.replace('global::', '')
        if token.startswith(self._prefix + self._namespace):
            token = token[len(self._prefix):]
        if token == self._namespace or token.startswith(self._namespace + '.'):
            return {token}
        head, _, rest = token.partition('.')
        suffix = f'.{rest}' if rest else ''
        result = {target + suffix for target in self.aliases.get(head, ())}
        result.update(f'{imported}.{token}' for imported in self.imports)
        return result

    def namespace_alias_forms(self, name):
        """``Alias.Type`` spellings of ``name`` through aliases of an enclosing namespace.

        For example ``using S1Persistence = ScheduleOne.Persistence;`` with
        ``S1Persistence.LoadManager``.
        """
        forms = set()
        for alias, targets in self.aliases.items():
            for target in targets:
                if name.startswith(target + '.'):
                    form = f'{alias}.{name[len(target) + 1:]}'
                    pattern = r'\s*\.\s*'.join(re.escape(part) for part in form.split('.'))
                    if re.search(rf'(?<![\w.]){pattern}\b', self.text):
                        forms.add(form)
        return forms

    def references(self, change):
        name = change.source_name
        if any(q == name or q.startswith(name + '.') for q in self.qualified):
            return True
        if any(name in targets for targets in self.aliases.values()):
            return True
        if self.namespace_alias_forms(name):
            return True
        top = change.local_name.split('.')[0]
        outer = f'{change.namespace}.{top}' if change.namespace else top
        if outer != name and any(outer in targets for targets in self.aliases.values()):
            return change.local_name.split('.')[-1] in self.words
        return change.namespace in self.imports and top in self.words

    def uses(self, change):
        name = change.source_name
        found = {ModUse(kind, member, self.path)
                 for token, member, kind in self.typed
                 if member and name in self.candidates(token)}
        found.update(ModUse('direct', member, self.path) for member in self._accessed(change))
        return found

    def patches(self, change):
        return any(kind == 'harmony' and change.source_name in self.candidates(token)
                   for token, _, kind in self.typed)

    def mentions(self, member):
        """Heuristic: the member name is a string literal or a member access here."""
        return member in self.strings or re.search(rf'\.\s*{re.escape(member)}\b', self.text)

    def _accessed(self, change):
        name = change.source_name
        if name in self._access_cache:
            return self._access_cache[name]
        tokens = {alias for alias, targets in self.aliases.items() if name in targets}
        if change.namespace in self.imports and '.' not in change.local_name:
            tokens.add(change.local_name)
        tokens.update(q for q in self.qualified if q == name)
        tokens.update(self.namespace_alias_forms(name))
        # A fully qualified chain such as Ns.Type.Member.Call() names Member directly.
        members = {q[len(name) + 1:].split('.')[0] for q in self.qualified
                   if q.startswith(name + '.')}
        for token in tokens:
            forms = [re.escape(token)]
            if token.startswith(self._namespace):
                forms.append(re.escape(self._prefix + token))
            for form in forms:
                members.update(re.findall(rf'(?<![\w.]){form}\s*\.\s*(\w+)', self.text))
        self._access_cache[name] = members
        return members


class ModIndex:
    """Static index of how the mod's source uses game types."""

    def __init__(self, files, namespace='ScheduleOne', prefix='Il2Cpp'):
        self.files = [_ModFile(path, source, namespace, prefix)
                      for path, source in sorted(files.items())]

    @classmethod
    def from_directory(cls, root, sources, namespace='ScheduleOne', prefix='Il2Cpp'):
        files = {}
        for source in sources:
            for path in sorted((Path(root) / source).rglob('*.cs')):
                relative = path.relative_to(root)
                if {'obj', 'bin'} & set(relative.parts):
                    continue
                files[relative.as_posix()] = path.read_text(encoding='utf-8-sig', errors='replace')
        return cls(files, namespace, prefix)

    def referencing(self, change):
        return [mod_file for mod_file in self.files if mod_file.references(change)]


# --------------------------------------------------------------------------------------
# Revision analysis
# --------------------------------------------------------------------------------------

@dataclass
class MemberFinding:
    change: MemberChange
    uses: list
    heuristic: list

    @property
    def breaking(self):
        if self.change.change == 'overload added':
            return any(use.kind in NAME_LOOKUP_KINDS for use in self.uses)
        return bool(self.uses)


@dataclass
class TypeReport:
    change: TypeChange
    severity: str
    files: list
    patched: bool
    findings: list
    patched_members: list = field(default_factory=list)


@dataclass
class Analysis:
    changes: list  # (status, path)
    reports: list
    focus: list  # (area, [paths])
    other: Counter  # (area, status letter) -> unreferenced file count
    added: list = field(default_factory=list)  # new archive files the mod does not reference

    def count(self, severity):
        return sum(1 for report in self.reports if report.severity == severity)


def assess(change, index):
    """Classify one changed game type against the mod usage index, or return None."""
    if change.status == 'added' or '_003C' in change.name:
        return None  # New or compiler-generated types cannot be used by existing mod code.
    files = index.referencing(change)
    if not files:
        return None
    patched = any(mod_file.patches(change) for mod_file in files)
    uses = set().union(*(mod_file.uses(change) for mod_file in files))
    patched_members = sorted({use.member for use in uses if use.kind == 'harmony'})
    findings = []
    for member in change.members:
        if member.change == 'added':
            continue
        direct = sorted((use for use in uses if use.member == member.name),
                        key=lambda use: (STRONG_KINDS.index(use.kind), use.path))
        heuristic = [] if direct else [f.path for f in files if f.mentions(member.name)]
        if direct or heuristic:
            findings.append(MemberFinding(member, direct, heuristic))
    if change.status == 'removed' or any(finding.breaking for finding in findings):
        severity = 'breaking'
    elif patched or findings:
        severity = 'review'
    else:
        severity = 'info'
    return TypeReport(change, severity, [mod_file.path for mod_file in files], patched, findings,
                      patched_members)


def _area(config, path):
    root = config['archive_root'].rstrip('/') + '/'
    if not path.startswith(root):
        return '(archive tooling)'
    parts = path[len(root):].split('/')
    return parts[0] if len(parts) > 1 else '(root namespace)'


def analyze(config, index, changes, read):
    """Analyse one archive revision.

    ``changes`` is a list of ``(status, path)`` pairs from ``git diff --name-status``.
    ``read(side, path)`` returns the file text at the parent (``'old'``) or the
    revision (``'new'``) or ``None`` when it does not exist there.
    """
    root = config['archive_root'].rstrip('/') + '/'
    before, after = {}, {}
    for status, path in changes:
        if path.startswith(root) and path.endswith('.cs'):
            if not status.startswith('A'):
                merge_declarations(before, parse_declarations(read('old', path) or '', path))
            if not status.startswith('D'):
                merge_declarations(after, parse_declarations(read('new', path) or '', path))
    reports, referenced = [], set()
    for change in diff_declarations(before, after):
        report = assess(change, index)
        if report:
            reports.append(report)
            referenced.update(path for path in (change.path, change.previous_path) if path)
    other, added = Counter(), []
    for status, path in changes:
        if path not in referenced:
            other[(_area(config, path), status[:1])] += 1
            if status.startswith('A') and path.startswith(root):
                added.append(path)
    focus = []
    for area in config.get('focus_areas', []):
        matched = [path for _, path in changes
                   if any(fnmatch.fnmatchcase(path, pattern) for pattern in area['paths'])]
        if matched:
            focus.append((area, matched))
    rank = {severity: position for position, severity in enumerate(SEVERITIES)}
    reports.sort(key=lambda report: (rank[report.severity], report.change.name))
    return Analysis(changes, reports, focus, other, added)


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------

@dataclass
class Context:
    archive: str
    branch: str
    revision: str
    parent: str
    mod_repository: str
    mod_revision: str
    run_url: str = ''


def _code(value):
    value = str(value).replace('`', "'").replace('\n', ' ')
    return f'`{value}`'


def _clip(value, limit=MAX_SIGNATURE):
    value = str(value).replace('`', "'")
    return value if limit is None or len(value) <= limit else value[:limit - 1] + '…'


def _file_link(context, path):
    return f'[{_code(path)}](https://github.com/{context.mod_repository}/blob/{context.mod_revision}/{path})'


def _compare_url(context, path=None):
    url = f'https://github.com/{context.archive}/compare/{context.parent}...{context.revision}'
    if path:
        url += '#diff-' + hashlib.sha256(path.encode('utf-8')).hexdigest()
    return url


def _usage_text(finding):
    if finding.uses:
        grouped = {}
        for use in finding.uses:
            grouped.setdefault(use.kind, []).append(Path(use.path).name)
        return '; '.join(f'{KIND_TEXT[kind]} in ' + ', '.join(_code(p) for p in sorted(set(paths)))
                         for kind, paths in grouped.items())
    names = sorted({Path(path).name for path in finding.heuristic})
    return 'name appears in ' + ', '.join(_code(name) for name in names) + ' (heuristic)'


def _diff_block(report, max_lines):
    """Render declaration changes; ``max_lines=None`` (full report) also keeps whole signatures."""
    change = report.change
    limit = None if max_lines is None else MAX_SIGNATURE
    lines = []
    if change.header_before != change.header_after:
        if change.header_before:
            lines.append(f'- {_clip(change.header_before, limit)}')
        if change.header_after:
            lines.append(f'+ {_clip(change.header_after, limit)}')
    for member in change.members:
        lines += [f'- {_clip(sig, limit)}' for sig in member.before]
        lines += [f'+ {_clip(sig, limit)}' for sig in member.after]
    if not lines:
        return []
    hidden = len(lines) - max_lines if max_lines is not None and len(lines) > max_lines else 0
    if hidden:
        lines = lines[:max_lines] + [f'  … {hidden} more line(s); see the upstream diff']
    return ['<details><summary>Declaration changes</summary>', '', '```diff', *lines, '```',
            '</details>', '']


def _render_report(report, context, style, cap, links=True):
    change = report.change
    status = ' — **type removed**' if change.status == 'removed' else ''
    patched = ' · patched by the mod' if report.patched else ''
    lines = [f'#### {_code(change.name)}{status}{patched}',
             f'[Upstream diff of {_code(change.path)}]({_compare_url(context, change.path)})', '']
    if change.previous_path:
        lines[-1:-1] = [f'Moved from {_code(change.previous_path)}.']
    files = report.files
    if links:
        shown = ', '.join(_file_link(context, path) for path in files[:MAX_LINKED_FILES])
    else:
        shown = ', '.join(_code(path) for path in files[:MAX_LINKED_FILES])
    extra = f' and {len(files) - MAX_LINKED_FILES} more' if len(files) > MAX_LINKED_FILES else ''
    lines += [f'Used by: {shown}{extra}', '']
    if report.patched_members:
        changed = {finding.change.name for finding in report.findings}
        lines += ['Mod patches: ' + ', '.join(
            _code(name) + ('' if name in changed else ' (unchanged)')
            for name in report.patched_members), '']
    if report.findings:
        lines += ['| Member | Change | Mod usage |', '|---|---|---|']
        lines += [f'| {_code(f.change.name)} | {f.change.change} | {_usage_text(f)} |'
                  for f in report.findings]
        lines.append('')
    if style == 'full':
        lines += _diff_block(report, cap)
    return lines


def _summary_line(report, context):
    change = report.change
    counts = Counter(member.change for member in change.members)
    parts = [f'{counts[kind]} {kind}' for kind in ('added', 'changed', 'removed') if counts[kind]]
    header = ['declaration header changed'] if change.header_before != change.header_after else []
    files = ', '.join(_code(Path(path).name) for path in report.files[:4])
    more = f' +{len(report.files) - 4}' if len(report.files) > 4 else ''
    return (f'- [{_code(change.name)}]({_compare_url(context, change.path)}): '
            f'{", ".join(parts + header) or change.status}; used by {files}{more}')


# Rendering per compaction level: severity -> (style, diff line cap), plus whether to link files.
# Styles: 'full' renders tables and diffs, 'table' drops diffs, 'line' is one line per type.
COMPACTION_LEVELS = (
    ({'breaking': ('full', 200), 'review': ('full', 200), 'info': ('full', 200)}, True),
    ({'breaking': ('full', 40), 'review': ('full', 40), 'info': ('line', 0)}, True),
    ({'breaking': ('full', 40), 'review': ('table', 0), 'info': ('line', 0)}, False),
    ({'breaking': ('table', 0), 'review': ('line', 0), 'info': ('line', 0)}, False),
    ({'breaking': ('line', 0), 'review': ('line', 0), 'info': ('line', 0)}, False),
)
# The workflow artifact is not size-limited, so it shows every declaration change.
FULL_REPORT = ({severity: ('full', None) for severity in SEVERITIES}, True)


def render_body(config, context, version, analysis, level=0):
    """Render a report body.

    Higher ``level`` values produce more compact issue bodies; ``level=None`` renders
    the uncapped full report used for the workflow artifact.
    """
    full = level is None
    styles, links = FULL_REPORT if full else COMPACTION_LEVELS[min(level, len(COMPACTION_LEVELS) - 1)]
    statuses = Counter(status[:1] for status, _ in analysis.changes)
    revision_url = f'https://github.com/{context.archive}/commit/{context.revision}'
    heading = f'Game version {_code(version)}' if version else 'Archive declaration update'
    lines = [marker(context.archive, context.branch, context.revision),
             f'## {heading} on archive branch {_code(context.branch)}', '',
             '| | |', '|---|---|',
             f'| Archive revision | [{context.revision[:12]}]({revision_url}) · '
             f'[compare with parent]({_compare_url(context)}) |',
             f'| Mod source analysed | [{context.mod_revision[:12]}](https://github.com/'
             f'{context.mod_repository}/tree/{context.mod_revision}) |',
             f'| Archive files changed | {len(analysis.changes)} (added {statuses["A"]} · '
             f'modified {statuses["M"]} · deleted {statuses["D"]}) |',
             f'| Mod-referenced game types changed | {len(analysis.reports)} |']
    lines += [f'| {SEVERITY_TITLE[s]} | {analysis.count(s)} |' for s in SEVERITIES]
    if context.run_url:
        lines.append(f'| Full report | [workflow run artifacts]({context.run_url}) |')
    lines += ['',
              '> [!NOTE]',
              '> Automated static triage of stripped Mono declarations: an investigation trigger, '
              'not a confirmed bug or compatibility result. Method bodies, assets and IL2CPP '
              'behaviour are not compared, and usage matching is heuristic: expect some false '
              'positives, and dynamic lookups the index cannot see.', '']

    for severity in SEVERITIES:
        reports = [report for report in analysis.reports if report.severity == severity]
        if not reports:
            continue
        lines += [f'### {SEVERITY_TITLE[severity]}', '', f'_{SEVERITY_HELP[severity]}_', '']
        style, cap = styles[severity]
        if style == 'line':
            lines += [_summary_line(report, context) for report in reports] + ['']
            continue
        if severity == 'info':
            lines += ['<details><summary>Show changes</summary>', '']
        for report in reports:
            lines += _render_report(report, context, style, cap, links)
        if severity == 'info':
            lines += ['</details>', '']
    if not analysis.reports:
        lines += ['### Mod impact', '',
                  'No changed declaration matches a game type the mod references. A new game '
                  'version still needs a build and regression run against refreshed assemblies.', '']

    if analysis.focus:
        lines += ['### Focus areas', '',
                  '_Subsystems listed in `.github/archive-watch.json` that carry extra checks._', '']
        for area, paths in analysis.focus:
            lines += [f'#### {area["name"]}', '', area.get('notes', ''), '',
                      'Changed: ' + ', '.join(f'[{_code(path.split("/")[-1])}]'
                                              f'({_compare_url(context, path)})' for path in paths), '']
            lines += [f'- [ ] {check}' for check in area.get('checks', [])] + ['']

    if analysis.other:
        areas = sorted({area for area, _ in analysis.other},
                       key=lambda area: (-sum(analysis.other[(area, s)] for s in 'AMD'), area))
        lines += ['### Other archive changes', '',
                  '_Not referenced by the mod. Scan for new systems the dedicated server may need '
                  'to support, suppress or synchronize._', '',
                  '<details><summary>Changed files by area</summary>', '',
                  '| Area | Added | Modified | Deleted |', '|---|---|---|---|']
        lines += [f'| {_code(area)} | {analysis.other[(area, "A")]} | {analysis.other[(area, "M")]} '
                  f'| {analysis.other[(area, "D")]} |' for area in areas]
        lines += ['', '</details>', '']
        if analysis.added and (full or level < 3):
            shown = analysis.added if full else analysis.added[:150]
            root = config['archive_root'].rstrip('/') + '/'
            lines += [f'<details><summary>New game files ({len(analysis.added)})</summary>', '']
            lines += [f'- {_code(path[len(root):])}' for path in shown]
            if len(analysis.added) > len(shown):
                lines.append(f'- … {len(analysis.added) - len(shown)} more')
            lines += ['', '</details>', '']

    lines += ['### Checklist', '',
              '- [ ] Resolve every 🔴 item: update Harmony targets, reflection names, `___field` '
              'injections and direct references in both the `MONO` and `IL2CPP` branches.',
              '- [ ] Review 🟠 items; record a change or a no-change rationale for each.',
              '- [ ] Skim the upstream compare and *Other archive changes* for new systems the '
              'dedicated server should support, suppress or synchronize.',
              '- [ ] Refresh the private Mono and IL2CPP game assembly branches; record the tested '
              'game version and assembly revisions.',
              '- [ ] Build all four configurations and run the shared regression suite for the '
              'proposed mod commit; link the passing run. String-based Harmony and reflection '
              'targets fail at runtime, not at build time.',
              '- [ ] Record live-game validation as performed or explicitly not performed. CI does '
              'not run the game.',
              '- [ ] Once accounted for, advance this branch\'s baseline in '
              '`.github/archive-watch.json` in a reviewed PR.', '',
              'Do not infer a regression from this notification alone, and do not weaken server '
              'authorization to resolve one.']
    return '\n'.join(lines)


def subject_version(subject):
    """Extract the game version from a trusted archive commit subject pattern only."""
    match = VERSION_SUBJECT.fullmatch(subject)
    return match.group(1).strip() if match else None


def investigation(config, context, subject, analysis, limit=ISSUE_BODY_LIMIT):
    """Build the issue for one revision, or ``None`` when nothing warrants one."""
    version = subject_version(subject)
    if not version and not analysis.reports and not analysis.focus:
        return None
    body = None
    for level in range(len(COMPACTION_LEVELS)):
        body = render_body(config, context, version, analysis, level)
        if len(body) <= limit:
            break
    else:
        note = '\n\n_Report truncated. The full report is attached to the workflow run._'
        print(f'warning: {context.branch} {context.revision[:12]} report truncated')
        body = body[:limit - len(note)] + note
    breaking, review = analysis.count('breaking'), analysis.count('review')
    impact = (f'{breaking} likely breaking, {review} to review' if breaking or review
              else 'no direct mod impact detected')
    name = version or context.revision[:12]
    labels = list(config.get('labels', []))
    if breaking and config.get('breaking_label'):
        labels.append(config['breaking_label'])
    item = {'title': f'Game update {context.branch} / {name}: {impact}', 'body': body}
    if labels:
        item['labels'] = labels
    return item


# --------------------------------------------------------------------------------------
# Git and GitHub plumbing
# --------------------------------------------------------------------------------------

def existing_markers(pages):
    result = set()
    for page in pages:
        for issue in page:
            if 'pull_request' not in issue:
                result.update(re.findall(r'<!-- s1ds-archive-watch:[^\r\n]+? -->', issue.get('body') or ''))
    return result


def read_blobs(directory, specs):
    """Read ``revision:path`` specs in one ``git cat-file --batch`` call."""
    if not specs:
        return {}
    output = subprocess.run(['git', 'cat-file', '--batch'], cwd=directory, check=True,
                            capture_output=True, timeout=300,
                            input=''.join(f'{spec}\n' for spec in specs).encode('utf-8')).stdout
    blobs, offset = {}, 0
    for spec in specs:
        end = output.index(b'\n', offset)
        header = output[offset:end].split()
        offset = end + 1
        if len(header) == 3 and header[1] == b'blob':
            size = int(header[2])
            blobs[spec] = output[offset:offset + size].decode('utf-8', errors='replace')
            offset += size + 1
    return blobs


def inspect_branch(config, branch, baseline, directory, index, context_for, inclusive=False):
    """Yield investigations for revisions after ``baseline`` (from it, if ``inclusive``)."""
    run('git', 'init', '--bare', directory)
    run('git', 'fetch', '--no-tags', f'https://github.com/{config["repository"]}.git',
        f'refs/heads/{branch}:refs/heads/watched', cwd=directory)
    # A rewritten branch must be investigated instead of silently resetting its baseline.
    run('git', 'merge-base', '--is-ancestor', baseline, 'watched', cwd=directory)
    # A replay names the first revision to report, so exclude only its parents.
    excluded = f'{baseline}^@' if inclusive else baseline
    revisions = run('git', 'rev-list', '--reverse', '--topo-order', 'watched', '--not',
                    excluded, cwd=directory).splitlines()
    for revision in revisions:
        parent = run('git', 'rev-parse', f'{revision}^', cwd=directory)
        subject = run('git', 'show', '-s', '--format=%s', revision, cwd=directory)
        # NUL-delimited output keeps non-ASCII paths literal instead of display-quoted.
        fields = run('git', 'diff', '--name-status', '-z', '--no-renames', parent, revision,
                     cwd=directory).split('\0')
        changes = list(zip(fields[0:-1:2], fields[1::2]))
        sources = [path for _, path in changes if path.endswith('.cs')]
        blobs = read_blobs(directory, [f'{rev}:{path}' for rev in (parent, revision)
                                       for path in sources])
        sides = {'old': parent, 'new': revision}
        analysis = analyze(config, index, changes,
                           lambda side, path: blobs.get(f'{sides[side]}:{path}'))
        context = context_for(branch, revision, parent)
        item = investigation(config, context, subject, analysis)
        if item:
            yield (marker(config['repository'], branch, revision), item,
                   (subject_version(subject), analysis, context))


def ensure_labels(repository, labels, api=run):
    for label in labels:
        try:
            api('gh', 'api', f'repos/{repository}/labels/{quote(label, safe="")}')
        except subprocess.CalledProcessError:
            api('gh', 'api', f'repos/{repository}/labels', '--method', 'POST',
                '-f', f'name={label}', '-f', 'color=d93f0b' if 'break' in label else 'color=1d76db')


def publish(items, seen, repository, dry_run, api=run):
    published = []
    for key, item in items:
        if key in seen:
            continue
        print(json.dumps({'title': item['title'], 'labels': item.get('labels', [])}))
        if not dry_run:
            api('gh', 'api', f'repos/{repository}/issues', '--method', 'POST',
                '--input', '-', data=json.dumps(item))
        seen.add(key)
        published.append(item)
    return len(published)


def _baselines(config):
    branches = dict(config['branches'])
    only, start = os.environ.get('WATCH_BRANCH', '').strip(), os.environ.get('WATCH_FROM', '').strip()
    if only:
        if only not in branches:
            raise SystemExit(f'Unknown archive branch {only!r}; expected one of {sorted(branches)}')
        branches = {only: branches[only]}
    if start:
        if not REVISION.fullmatch(start):
            raise SystemExit('WATCH_FROM must be a hexadecimal archive revision')
        if len(branches) != 1:
            raise SystemExit('WATCH_FROM requires WATCH_BRANCH')
        branches = {name: start for name in branches}
    return branches


def main():
    config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    repository = os.environ['GH_REPO']
    dry_run = os.environ.get('WATCH_DRY_RUN', 'true') == 'true'
    if not dry_run and os.environ.get('WATCH_FROM'):
        raise SystemExit('WATCH_FROM is only allowed for dry runs')
    branches = _baselines(config)
    # Replays are dry-run previews and also re-render revisions that already have issues.
    replay = bool(os.environ.get('WATCH_FROM', '').strip())
    report_dir = os.environ.get('WATCH_REPORT_DIR')
    mod_revision = os.environ.get('GITHUB_SHA') or run('git', 'rev-parse', 'HEAD', cwd=ROOT)
    run_url = ''
    if os.environ.get('GITHUB_RUN_ID'):
        run_url = (f'{os.environ.get("GITHUB_SERVER_URL", "https://github.com")}/'
                   f'{repository}/actions/runs/{os.environ["GITHUB_RUN_ID"]}')
    index = ModIndex.from_directory(ROOT, config['mod_sources'], config['game_namespace'],
                                    config.get('il2cpp_prefix', 'Il2Cpp'))

    def context_for(branch, revision, parent):
        return Context(config['repository'], branch, revision, parent, repository,
                       mod_revision, run_url)

    pages = json.loads(run('gh', 'api', '--paginate', '--slurp',
                           f'repos/{repository}/issues?state=all&per_page=100'))
    seen = existing_markers(pages)
    reports = []
    with tempfile.TemporaryDirectory(prefix='s1ds-archive-') as directory:
        for position, (branch, baseline) in enumerate(branches.items()):
            for key, item, (version, analysis, context) in inspect_branch(
                    config, branch, baseline, str(Path(directory) / str(position)), index,
                    context_for, inclusive=replay):
                if key in seen and not replay:
                    continue
                # Stage the artifact first: a failed write must leave the revision unpublished
                # so a rerun retries it instead of skipping it by its issue marker.
                if report_dir:
                    Path(report_dir).mkdir(parents=True, exist_ok=True)
                    full = render_body(config, context, version, analysis, level=None)
                    (Path(report_dir) / f'{branch}-{context.revision[:12]}.md').write_text(
                        f'# {item["title"]}\n\n{full}\n', encoding='utf-8')
                if not dry_run and item.get('labels'):
                    ensure_labels(repository, item['labels'])
                publish([(key, item)], set() if replay else seen, repository, dry_run)
                reports.append((item, analysis, context))

    summary = ['## Archive watcher', '',
               f'{len(reports)} new investigation(s); dry run: {dry_run}. '
               f'Mod source {mod_revision[:12]}, {len(index.files)} files indexed. '
               'No live-game tests performed.', '']
    if reports:
        summary += ['| Branch | Revision | Title |', '|---|---|---|']
        summary += [f'| {_code(c.branch)} | {c.revision[:12]} | {item["title"]} |'
                    for item, _, c in reports]
        summary.append('')
    text = '\n'.join(summary)
    for item, _, _ in reports:
        section = f'\n<details><summary>{item["title"]}</summary>\n\n{item["body"]}\n\n</details>\n'
        if len(text) + len(section) > STEP_SUMMARY_LIMIT:
            text += '\n_Further reports omitted; see the workflow artifacts._\n'
            break
        text += section
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write(text + '\n')


if __name__ == '__main__':
    main()
