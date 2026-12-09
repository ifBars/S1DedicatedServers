"""Track Schedule I game updates as one porting issue per game version.

Adapted from S1DedicatedServers' archive watcher. The watcher replays the
decompiled-declaration archive (``k073l/s1-codearchiver``) after a checked-in
baseline, parses the stripped declarations of every changed game file, diffs them
member by member and cross-references the result with a static index of how
S1API uses game types: Harmony patch targets, typed reflection lookups,
``___field`` injections, by-name ``ReflectionUtils`` lookups, ``using`` aliases
for both ``ScheduleOne`` and ``Il2CppScheduleOne``, and member accesses.

Unlike the dedicated-server watcher, builds are grouped by game version: every
``0.4.8fN`` build on every watched archive branch belongs to the single
``0.4.8`` issue. The issue body is a cumulative report (last build of the
previous version to the newest ``0.4.8`` build) and is rewritten when a new build
arrives; each new build also gets a comment with its own incremental report,
analysed against the port branch when one exists. Checked checklist items and the
maintainer notes section survive those rewrites.

The output is triage ("what in S1API probably needs to change"), never a
compatibility verdict: stripped Mono declarations say nothing about method
bodies, assets or IL2CPP behaviour, and the usage index is heuristic. Archive
code is never executed and commit text other than the version is never copied.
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
CONFIG_PATH = ROOT / '.github/game-update-watch.json'

# GitHub rejects issue and comment bodies above 65536 characters; leave headroom.
ISSUE_BODY_LIMIT = 60000
STEP_SUMMARY_LIMIT = 900000
MAX_SIGNATURE = 240
MAX_LINKED_FILES = 8
EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'

VERSION_SUBJECT = re.compile(r'Auto-update for version ([0-9A-Za-z. -]+)')
BUILD = re.compile(r'(\d+\.\d+\.\d+)(?:f(\d+))?')
REVISION = re.compile(r'[0-9a-f]{7,40}')
GIT_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,199}')

# Project-specific names come from the config (see ``configure``); these are S1API's.
PROJECT = 'S1API'
MARKER_PREFIX = 's1api-game-update'
LEGACY_MARKER_PREFIX = ''
OTHER_CHANGES_HINT = 'Scan for new systems S1API could wrap or must account for.'
NOTES_START = f'<!-- {MARKER_PREFIX}-notes:start -->'
NOTES_END = f'<!-- {MARKER_PREFIX}-notes:end -->'
DEFAULT_NOTES = ('_Maintainers: text between the notes markers survives automatic updates. '
                 'Record decisions, no-change rationales and test evidence here or in comments._')

SEVERITIES = ('breaking', 'review', 'info')
_SEVERITY_TITLE = {
    'breaking': '🔴 Likely needs {project} changes',
    'review': '🟠 Needs review',
    'info': '🟡 Referenced by {project}, low risk',
}
_SEVERITY_HELP = {
    'breaking': 'A member {project} patches, reflects on or references directly was removed or '
                'changed, an overload added to it makes a name-only Harmony target or reflection '
                'lookup ambiguous, or a type {project} uses no longer exists.',
    'review': 'A type {project} patches changed elsewhere, or a changed member shares its name '
              'with a string or member access in a file that uses the type.',
    'info': 'A type {project} references changed, but none of the changes touch members '
            '{project} is known to use.',
}


def severity_title(severity):
    return _SEVERITY_TITLE[severity].format(project=PROJECT)


def severity_help(severity):
    return _SEVERITY_HELP[severity].format(project=PROJECT)


def configure(config):
    """Apply the project name and marker prefixes of a watcher config."""
    global PROJECT, MARKER_PREFIX, LEGACY_MARKER_PREFIX, OTHER_CHANGES_HINT, NOTES_START, NOTES_END
    PROJECT = config.get('project', 'S1API')
    MARKER_PREFIX = config.get('marker_prefix', 's1api-game-update')
    LEGACY_MARKER_PREFIX = config.get('legacy_marker_prefix', '')
    OTHER_CHANGES_HINT = config.get(
        'other_changes_hint', f'Scan for new systems {PROJECT} could wrap or must account for.')
    NOTES_START = f'<!-- {MARKER_PREFIX}-notes:start -->'
    NOTES_END = f'<!-- {MARKER_PREFIX}-notes:end -->'

# Usage kinds that tie a specific member to a game type.
KIND_TEXT = {
    'harmony': 'Harmony patch target',
    'harmony-signature': 'Harmony patch target (explicit parameter types)',
    'reflection': 'reflection lookup',
    'field-injection': 'Harmony `___field` injection',
    'by-name': 'by-name reflection (receiver type inferred)',
    'direct': 'direct reference',
}
STRONG_KINDS = tuple(KIND_TEXT)
# Usage kinds that resolve a member by name alone, so a new overload makes them ambiguous.
NAME_LOOKUP_KINDS = ('harmony', 'reflection')
HARMONY_KINDS = ('harmony', 'harmony-signature')


def run(*args, cwd=None, data=None):
    return subprocess.run(args, cwd=cwd, input=data, text=True, encoding='utf-8', check=True,
                          capture_output=True, timeout=300).stdout.strip()


def issue_marker(archive, series):
    return f'<!-- {MARKER_PREFIX}:{archive}:{series} -->'


def build_marker(branch, revision):
    return f'<!-- {MARKER_PREFIX}-build:{branch}:{revision} -->'


def version_key(series):
    return tuple(int(part) for part in series.split('.'))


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
_ANY_TYPEOF = re.compile(r'\btypeof\s*\(')  # also generic types such as typeof(List<T>)
# Text between two attributes that ends one declaration, so they annotate different targets.
_DECLARATION_BREAK = re.compile(r'[{};]|=>')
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
    def __init__(self, path, source, namespace, prefix, by_name_calls=()):
        self.path = path
        text = _CODE_COMMENT.sub('', source)
        self.text = text
        self.words = set(re.findall(r'\w+', text))
        self.strings = {value for value in _STRING.findall(text) if re.fullmatch(r'\w+', value)}
        # Member names passed to by-name reflection helpers whose receiver is an instance,
        # for example ReflectionUtils.TryGetFieldOrProperty(slot, "IsLocked").
        self.by_name = set()
        if by_name_calls:
            calls = '|'.join(re.escape(call) for call in by_name_calls)
            self.by_name = set(re.findall(rf'\b(?:{calls})\s*\([^;"]*"(\w+)"', text))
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
        for group in self._harmony_groups():
            patch_class = self._patch_class(group[0], class_starts)
            if patch_class != owner:
                # Name-only attributes inherit a target only within their own patch class.
                target, owner = None, patch_class
            declared, name, signature, bare = None, None, False, False
            # Harmony merges the annotations of one method: [HarmonyPatch(typeof(T))],
            # [HarmonyPatch("Run")] and [HarmonyPatch(new Type[] { ... })] select Run(...).
            for match in group:
                arguments = (match.group(1) or '').strip()
                if not arguments:
                    bare = True
                    continue
                if arguments.startswith('new'):  # HarmonyPatch(Type[] argumentTypes, ...)
                    signature = signature or bool(_ANY_TYPEOF.search(arguments))
                    continue
                patched = _TYPEOF.match(arguments)  # the declaring type always comes first
                if patched:
                    declared = patched.group(1)
                scope = arguments[patched.end():] if patched else arguments
                member = _MEMBER_ARG.search(scope)
                if member:
                    name = name or member.group(1) or member.group(2)
                    # Parameter types after the member name select one overload, so a new
                    # overload cannot make the patch ambiguous.
                    signature = signature or bool(_ANY_TYPEOF.search(scope[member.end():]))
            if declared:
                target = declared
            elif bare and not name:
                target = None  # Bare [HarmonyPatch]: targets come from TargetMethods().
            if target and name:
                self.typed.add((target, name, 'harmony-signature' if signature else 'harmony'))
            elif declared:
                self.typed.add((declared, None, 'harmony'))
            scopes.extend((match.start(), target, owner) for match in group)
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

    def _harmony_groups(self):
        """Harmony attributes grouped by the declaration they annotate, in source order."""
        groups, previous = [], None
        for match in _HARMONY_ATTRIBUTE.finditer(self.text):
            if previous is None or _DECLARATION_BREAK.search(self.text, previous, match.start()):
                groups.append([])
            groups[-1].append(match)
            previous = match.end()
        return groups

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

        S1API aliases namespaces as well as types, for example
        ``using S1Persistence = ScheduleOne.Persistence;`` with ``S1Persistence.LoadManager``.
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
        # The receiver's type is unknown; a file that uses the type is the best evidence.
        found.update(ModUse('by-name', member, self.path) for member in self.by_name)
        return found

    def patches(self, change):
        return any(kind in HARMONY_KINDS and change.source_name in self.candidates(token)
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
            spellings = [token]
            if token.startswith(self._namespace):
                spellings.append(self._prefix + token)
            # Same dot rule as type detection: "Alias . Type . Member" names Member.
            forms = [r'\s*\.\s*'.join(re.escape(part) for part in spelling.split('.'))
                     for spelling in spellings]
            for form in forms:
                members.update(re.findall(rf'(?<![\w.]){form}\s*\.\s*(\w+)', self.text))
        self._access_cache[name] = members
        return members


class ModIndex:
    """Static index of how the mod's source uses game types."""

    def __init__(self, files, namespace='ScheduleOne', prefix='Il2Cpp', by_name_calls=(),
                 ref='', revision=''):
        self.files = [_ModFile(path, source, namespace, prefix, by_name_calls)
                      for path, source in sorted(files.items())]
        self.ref = ref
        self.revision = revision

    @classmethod
    def from_directory(cls, root, sources, namespace='ScheduleOne', prefix='Il2Cpp',
                       by_name_calls=()):
        files = {}
        for source in sources:
            for path in sorted((Path(root) / source).rglob('*.cs')):
                relative = path.relative_to(root)
                if {'obj', 'bin'} & set(relative.parts):
                    continue
                files[relative.as_posix()] = path.read_text(encoding='utf-8-sig', errors='replace')
        return cls(files, namespace, prefix, by_name_calls)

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
    patched_members = sorted({use.member for use in uses if use.kind in HARMONY_KINDS})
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



def analyze_range(config, directory, index, old, new):
    """Analyse the archive change from revision ``old`` to ``new`` in a fetched repository."""
    # NUL-delimited output keeps non-ASCII paths literal instead of display-quoted.
    fields = run('git', 'diff', '--name-status', '-z', '--no-renames', old, new,
                 cwd=directory).split('\0')
    changes = list(zip(fields[0:-1:2], fields[1::2]))
    sources = [path for _, path in changes if path.endswith('.cs')]
    blobs = read_blobs(directory, [f'{rev}:{path}' for rev in (old, new) for path in sources])
    sides = {'old': old, 'new': new}
    return analyze(config, index, changes, lambda side, path: blobs.get(f'{sides[side]}:{path}'))


# --------------------------------------------------------------------------------------
# Builds and version series
# --------------------------------------------------------------------------------------

def subject_version(subject):
    """Extract the game version from a trusted archive commit subject pattern only."""
    match = VERSION_SUBJECT.fullmatch(subject)
    return match.group(1).strip() if match else None


def build_label(version):
    """``'0.4.8f6 Alternate'`` -> ``('0.4.8', '0.4.8f6')``, or ``(None, None)``."""
    match = BUILD.match(version or '')
    if not match:
        return None, None
    return match.group(1), match.group(0)


@dataclass
class Build:
    branch: str
    revision: str
    parent: str
    date: str
    label: str  # '0.4.8f6' for version commits, '' for other archive commits
    series: str  # '0.4.8'; other archive commits inherit the running version
    counts: tuple = (0, 0, 0)  # breaking, review, info of the incremental report
    analysis: object = None
    context: object = None

    @property
    def key(self):
        return f'{self.branch}:{self.revision}'

    @property
    def name(self):
        return self.label or f'{self.series} archive revision {self.revision[:7]}'

    def state(self):
        return {'branch': self.branch, 'revision': self.revision, 'parent': self.parent,
                'date': self.date, 'label': self.label, 'counts': list(self.counts)}

    @classmethod
    def from_state(cls, series, data):
        return cls(str(data['branch']), str(data['revision']), str(data['parent']),
                   str(data.get('date', '')), str(data.get('label', '')), series,
                   tuple(int(value) for value in data.get('counts', (0, 0, 0)))[:3])


def history(branch, directory, ref):
    """First-parent history of an archive branch, oldest first, with version series."""
    output = run('git', 'log', '--first-parent', '--reverse', '--format=%H%x1f%P%x1f%cs%x1f%s',
                 ref, cwd=directory)
    builds, series = [], None
    for line in output.splitlines():
        revision, parents, date, subject = (line.split('\x1f') + ['', '', ''])[:4]
        found, label = build_label(subject_version(subject))
        if found:
            series = found
        builds.append(Build(branch, revision, (parents.split() or [EMPTY_TREE])[0], date,
                            label or '', series))
    return builds


def newest_build(builds, histories):
    """The newest build by game build number, then date, independent of branch order.

    Archive commits without a version label take the number of the last labelled build
    before them on their branch. Full ties keep the input order (the last one wins).
    """
    def build_number(build):
        number = 0
        for item in histories.get(build.branch, []):
            match = BUILD.match(item.label or '')
            if match and item.series == build.series:
                number = int(match.group(2) or 0)
            if item.revision == build.revision:
                break
        return number
    candidates = [build for build in builds if build.branch in histories]
    return sorted(candidates, key=lambda build: (build_number(build), build.date))[-1]         if candidates else None


def series_bounds(builds, series):
    """Return ``(anchor, first, latest)`` builds of ``series`` within one branch history.

    The anchor is the parent of the first build of the version, normally the last
    build of the previous version, so ``anchor..latest`` is the whole version's change.
    """
    members = [build for build in builds if build.series == series]
    if not members:
        return None
    previous = {build.revision: build for build in builds}
    return previous.get(members[0].parent), members[0], members[-1]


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
    mod_ref: str = ''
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


def _mod_source(context):
    ref = f'{_code(context.mod_ref)} @ ' if context.mod_ref else ''
    return (f'{ref}[{context.mod_revision[:12]}](https://github.com/{context.mod_repository}'
            f'/tree/{context.mod_revision})')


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
    patched = f' · patched by {PROJECT}' if report.patched else ''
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
        lines += [f'{PROJECT} patches: ' + ', '.join(
            _code(name) + ('' if name in changed else ' (unchanged)')
            for name in report.patched_members), '']
    if report.findings:
        lines += [f'| Member | Change | {PROJECT} usage |', '|---|---|---|']
        lines += [f'| {_code(f.change.name)} | {f.change.change} | {_usage_text(f)} |'
                  for f in report.findings]
        lines.append('')
    if style == 'full':
        lines += _diff_block(report, cap)
    return lines


def _change_text(change):
    counts = Counter(member.change for member in change.members)
    parts = [f'{counts[kind]} {kind}' for kind in ('added', 'changed', 'removed') if counts[kind]]
    header = ['declaration header changed'] if change.header_before != change.header_after else []
    return ', '.join(parts + header) or change.status


def _summary_line(report, context):
    change = report.change
    files = ', '.join(_code(Path(path).name) for path in report.files[:4])
    more = f' +{len(report.files) - 4}' if len(report.files) > 4 else ''
    return (f'- [{_code(change.name)}]({_compare_url(context, change.path)}): '
            f'{_change_text(change)}; used by {files}{more}')


def _name_line(report):
    findings = ', '.join(_code(finding.change.name) for finding in report.findings[:6])
    more = f' +{len(report.findings) - 6}' if len(report.findings) > 6 else ''
    return f'- {_code(report.change.name)}: {_change_text(report.change)}' + (
        f' (affects {findings}{more})' if findings else '')


# Rendering per compaction level: severity -> (style, diff line cap), plus whether to link files.
# Styles: 'full' renders tables and diffs, 'table' drops diffs, 'line' is one linked line per
# type and 'name' an unlinked one. Whole-version reports of large updates need the last levels.
COMPACTION_LEVELS = (
    ({'breaking': ('full', 200), 'review': ('full', 200), 'info': ('full', 200)}, True),
    ({'breaking': ('full', 40), 'review': ('full', 40), 'info': ('line', 0)}, True),
    ({'breaking': ('full', 40), 'review': ('table', 0), 'info': ('line', 0)}, False),
    ({'breaking': ('table', 0), 'review': ('line', 0), 'info': ('name', 0)}, False),
    ({'breaking': ('table', 0), 'review': ('name', 0), 'info': ('name', 0)}, False),
    ({'breaking': ('line', 0), 'review': ('name', 0), 'info': ('name', 0)}, False),
    ({'breaking': ('name', 0), 'review': ('name', 0), 'info': ('name', 0)}, False),
)
# The workflow artifact is not size-limited, so it shows every declaration change.
FULL_REPORT = ({severity: ('full', None) for severity in SEVERITIES}, True)

TRIAGE_NOTE = ['> [!NOTE]',
               '> Automated static triage of stripped Mono declarations: an investigation '
               'trigger, not a confirmed bug or compatibility result. Method bodies, assets, '
               'IL2CPP behaviour (including identical-code folding of patch targets) are not '
               'compared, and usage matching is heuristic: expect some false positives, and '
               'dynamic lookups the index cannot see.', '']


def _impact_counts(analysis):
    return tuple(analysis.count(severity) for severity in SEVERITIES)


def render_findings(config, context, analysis, level, heading='###'):
    """Severity sections, focus areas and unreferenced changes for one analysis."""
    full = level is None
    styles, links = FULL_REPORT if full else COMPACTION_LEVELS[min(level, len(COMPACTION_LEVELS) - 1)]
    sub = heading + '#'
    lines = []
    for severity in SEVERITIES:
        reports = [report for report in analysis.reports if report.severity == severity]
        if not reports:
            continue
        lines += [f'{heading} {severity_title(severity)} ({len(reports)})', '',
                  f'_{severity_help(severity)}_', '']
        style, cap = styles[severity]
        if style in ('line', 'name'):
            wrap = severity == 'info'
            lines += ['<details><summary>Show changes</summary>', ''] if wrap else []
            lines += [_summary_line(report, context) if style == 'line' else _name_line(report)
                      for report in reports] + ['']
            lines += ['</details>', ''] if wrap else []
            continue
        if severity == 'info':
            lines += ['<details><summary>Show changes</summary>', '']
        for report in reports:
            lines += [line.replace('#### ', sub + ' ', 1) if line.startswith('#### ') else line
                      for line in _render_report(report, context, style, cap, links)]
        if severity == 'info':
            lines += ['</details>', '']
    if not analysis.reports:
        lines += [f'{heading} {PROJECT} impact', '',
                  f'No changed declaration matches a game type {PROJECT} references. A new game '
                  'build still needs a build and test run against refreshed assemblies.', '']

    if analysis.focus:
        lines += [f'{heading} Focus areas', '',
                  '_Subsystems listed in `.github/game-update-watch.json` that carry extra '
                  'checks._', '']
        for area, paths in analysis.focus:
            lines += [f'{sub} {area["name"]}', '', area.get('notes', ''), '']
            if full or (level < 2 and len(paths) <= 12):
                lines += ['Changed: ' + ', '.join(f'[{_code(path.split("/")[-1])}]'
                                                  f'({_compare_url(context, path)})'
                                                  for path in paths), '']
            else:
                lines += [f'{len(paths)} changed file(s); see the full report or the compare.', '']
            lines += [f'- [ ] {check}' for check in area.get('checks', [])] + ['']

    if analysis.other:
        areas = sorted({area for area, _ in analysis.other},
                       key=lambda area: (-sum(analysis.other[(area, s)] for s in 'AMD'), area))
        lines += [f'{heading} Other archive changes', '',
                  f'_Not referenced by {PROJECT}. {OTHER_CHANGES_HINT}_', '',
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
    return lines


@dataclass
class SeriesUpdate:
    """Everything needed to render and publish one game version's issue."""
    series: str
    new: list  # new Build objects with analysis and context
    tracked: list  # Build objects already recorded in the issue
    cumulative: object  # Analysis from the anchor to the latest build
    context: Context  # compare anchor...latest, mod source of the cumulative analysis
    anchor: str = ''  # label of the anchor build (for example '0.4.7f12')
    port_branch: str = ''
    port_pr: dict = None
    newest: object = None  # the newest build across branches; defaults to the last one
    announced: set = field(default_factory=set)  # build keys a legacy issue already reported
    superseded: list = field(default_factory=list)  # open legacy issues to fold into this one
    legacy: list = field(default_factory=list)  # every earlier per-build issue of this version

    @property
    def builds(self):
        seen, result = set(), []
        for build in self.tracked + self.new:
            if build.key not in seen:
                seen.add(build.key)
                result.append(build)
        return result

    @property
    def latest(self):
        return self.newest or self.builds[-1]


def _state_comment(update):
    data = json.dumps({'series': update.series, 'builds': [b.state() for b in update.builds]},
                      separators=(',', ':'))
    return f'<!-- {MARKER_PREFIX}-state:{data} -->'


def parse_state(body):
    """Return the tracked builds recorded in an issue body, or ``None`` without state."""
    match = re.search(rf'<!-- {MARKER_PREFIX}-state:(\{{.*?\}}) -->', body or '')
    if not match:
        return None
    data = json.loads(match.group(1))
    return [Build.from_state(str(data['series']), entry) for entry in data.get('builds', [])]


def notes_section(body):
    """The maintainer notes region of an existing body, or the default text."""
    start, end = (body or '').find(NOTES_START), (body or '').find(NOTES_END)
    if start == -1 or end < start:
        return DEFAULT_NOTES
    return body[start + len(NOTES_START):end].strip() or DEFAULT_NOTES


def carry_checks(previous, body):
    """Keep checklist items that were ticked in ``previous`` ticked in ``body``."""
    ticked = set(re.findall(r'(?m)^\s*- \[[xX]\] (.+?)\s*$', previous or ''))
    if not ticked:
        return body
    return re.sub(r'(?m)^(\s*)- \[ \] (.+?)\s*$',
                  lambda m: f'{m.group(1)}- [x] {m.group(2)}' if m.group(2) in ticked else m.group(0),
                  body)


def _builds_table(update, config):
    def compare(build):
        return (f'[diff](https://github.com/{config["repository"]}/compare/'
                f'{build.parent}...{build.revision})')
    lines = ['| Build | Archive branch | Date | Change | 🔴 | 🟠 | 🟡 |', '|---|---|---|---|---|---|---|']
    for build in update.builds:
        new = ' 🆕' if any(build.key == item.key for item in update.new) else ''
        lines.append(f'| {_code(build.name)}{new} | {_code(build.branch)} | {build.date} | '
                     f'{compare(build)} | {build.counts[0]} | {build.counts[1]} | {build.counts[2]} |')
    port = ', analysed against the port branch when it exists' if config.get('port_branch') else ''
    return lines + ['', '_Counts are per build (incremental against the previous archive '
                        f'revision){port}._', '']


def _legacy_lines(update):
    """Links to the earlier per-build issues this one replaces, with their open items."""
    if not update.legacy:
        return []
    lines = ['### Earlier per-build issues', '',
             '_These issues were consolidated into this one. Each shows how many of its '
             'checklist items were left unticked; track the remaining work in the checklist '
             'below._', '']
    for issue in sorted(update.legacy, key=lambda item: item['number']):
        body = issue.get('body') or ''
        open_items = len(re.findall(r'(?m)^\s*- \[ \] ', body))
        total = open_items + len(re.findall(r'(?m)^\s*- \[[xX]\] ', body))
        lines.append(f'- #{issue["number"]}: {open_items} of {total} checklist items unticked')
    return lines + ['']


def _checklist(config, update):
    port = update.port_branch or config.get('port_branch', '').format(series=update.series)
    return [f'- [ ] {item.format(series=update.series, port_branch=port)}'
            for item in config.get('checklist', [])]


def _default_branches(config):
    return {name for name in config['branches']
            if _branch(config, name).get('channel') == 'default'}


def render_issue(config, update, previous_body='', level=0):
    """Render the issue body. ``level=None`` renders the uncapped artifact report."""
    context, latest = update.context, update.latest
    counts = _impact_counts(update.cumulative)
    statuses = Counter(status[:1] for status, _ in update.cumulative.changes)
    if update.port_pr:
        pr = update.port_pr
        port = (f'{_code(update.port_branch)} · [#{pr["number"]}]({pr["html_url"]}) '
                f'({"merged" if pr.get("merged_at") else pr.get("state", "open")})')
    elif update.port_branch:
        port = f'{_code(update.port_branch)} (no pull request yet)'
    else:
        expected = config.get('port_branch', '').format(series=update.series)
        port = f'not created yet (expected {_code(expected)})' if expected else 'not created yet'
    anchor = f' ({_code(update.anchor)})' if update.anchor else ''
    shipped = (f'the shipped {PROJECT} line ({_code(context.mod_ref)})' if context.mod_ref
               else f'the {PROJECT} source of the analysed commit')
    lines = [issue_marker(config['repository'], update.series), _state_comment(update),
             f'## Schedule I {update.series}: {PROJECT} porting tracker', '',
             f'_One issue per game version. New {update.series} builds on any watched archive '
             'branch refresh this report and add a comment here instead of opening new issues._',
             '',
             '| | |', '|---|---|',
             f'| Latest build | {_code(latest.name)} on {_code(latest.branch)} |',
             f'| Whole-version compare | [{context.parent[:12]}{anchor} … {context.revision[:12]}]'
             f'({_compare_url(context)}) on {_code(context.branch)} |',
             f'| Archive files changed | {len(update.cumulative.changes)} (added {statuses["A"]} · '
             f'modified {statuses["M"]} · deleted {statuses["D"]}) |',
             f'| {PROJECT} source analysed | {_mod_source(context)} |']
    if config.get('port_branch'):
        lines.append(f'| Port branch | {port} |')
    lines += [f'| {severity_title(s)} | {counts[i]} |' for i, s in enumerate(SEVERITIES)]
    if context.run_url:
        lines.append(f'| Full report | [workflow run artifacts]({context.run_url}) |')
    live = [build for build in update.builds if build.branch in _default_branches(config)]
    if live:
        lines += ['', '> [!IMPORTANT]', f'> {update.series} reached the default game branch '
                  f'({_code(live[0].branch)}) with {_code(live[0].name)}. Plan the stable {PROJECT} '
                  'release (see the checklist).']
    lines += ['', '### Builds', '', *_builds_table(update, config), *_legacy_lines(update),
              '### Port notes', '', NOTES_START, notes_section(previous_body), NOTES_END, '',
              *TRIAGE_NOTE,
              f'_The sections below compare the whole version against {shipped}: they map the '
              'porting scope and do not shrink as the port progresses._', '']
    lines += render_findings(config, context, update.cumulative, level)
    lines += ['### Checklist', '', *_checklist(config, update), '',
              'Do not infer a regression from this report alone. Checked items and the port '
              'notes are kept when this issue is refreshed.']
    return carry_checks(previous_body, '\n'.join(lines))


def render_comment(config, update, build, level=0, reopened=False, first_on_default=False):
    """Render the comment for one new build. ``level=None`` renders the uncapped report."""
    context = build.context
    counts = build.counts
    lines = [build_marker(build.branch, build.revision),
             f'### New build: {_code(build.name)} on {_code(build.branch)}', '',
             '| | |', '|---|---|',
             f'| Archive change | [{context.parent[:12]} … {context.revision[:12]}]'
             f'({_compare_url(context)}) ({len(build.analysis.changes)} files) |',
             f'| {PROJECT} source analysed | {_mod_source(context)} |']
    lines += [f'| {severity_title(s)} | {counts[i]} |' for i, s in enumerate(SEVERITIES)]
    lines.append('')
    if reopened:
        lines += ['> [!WARNING]', f'> Reopened: this build likely breaks {PROJECT} code that was '
                  f'already ported to {update.series}.', '']
    if first_on_default:
        lines += ['> [!IMPORTANT]', f'> {update.series} reached the default game branch '
                  f'({_code(build.branch)}). Plan the stable {PROJECT} release (see the checklist).', '']
    lines += render_findings(config, context, build.analysis, level, heading='####')
    lines += [f'_The issue body now holds the refreshed whole-{update.series} report._']
    return '\n'.join(lines)


def _fit(render, limit):
    body = None
    for level in range(len(COMPACTION_LEVELS)):
        body = render(level)
        if len(body) <= limit:
            return body
    note = '\n\n_Report truncated. The full report is attached to the workflow run._'
    print('warning: report truncated')
    return body[:limit - len(note)] + note


def issue_title(update):
    breaking, review, _ = _impact_counts(update.cumulative)
    impact = (f'{breaking} likely breaking, {review} to review' if breaking or review
              else f'no direct {PROJECT} impact detected')
    latest = update.latest
    return f'Game update {update.series}: {impact} (latest {latest.name} on {latest.branch})'


def issue_labels(config, update):
    labels = list(config.get('labels', []))
    if update.cumulative.count('breaking') and config.get('breaking_label'):
        labels.append(config['breaking_label'])
    return labels


def comment_worthy(build):
    """Version builds always notify; other archive commits only when they touch the project."""
    return bool(build.label) or any(build.counts) or bool(build.analysis.focus)


# --------------------------------------------------------------------------------------
# Git and GitHub plumbing
# --------------------------------------------------------------------------------------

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


class ModSources:
    """Indexes project source at named branches, fetched shallowly into a scratch repository.

    The empty ref names the checked-out working tree (the commit the workflow runs on).
    """

    def __init__(self, config, repository, directory):
        self.config = config
        self.repository = repository
        self.directory = directory
        self.url = f'https://github.com/{repository}.git'
        self._indexes = {}
        if directory:
            run('git', 'init', '--bare', directory)

    def branch_exists(self, ref):
        if not ref or not GIT_REF.fullmatch(ref):
            return False
        return bool(run('git', 'ls-remote', '--heads', self.url, f'refs/heads/{ref}',
                        cwd=self.directory))

    def index(self, ref):
        if ref not in self._indexes and not ref:
            revision = os.environ.get('GITHUB_SHA') or run('git', 'rev-parse', 'HEAD', cwd=ROOT)
            local = ModIndex.from_directory(ROOT, self.config['mod_sources'],
                                            self.config['game_namespace'],
                                            self.config.get('il2cpp_prefix', 'Il2Cpp'),
                                            self.config.get('by_name_reflection_calls', ()))
            local.revision = revision
            self._indexes[ref] = local
        if ref not in self._indexes:
            if not GIT_REF.fullmatch(ref):
                raise SystemExit(f'Invalid {PROJECT} branch name {ref!r}')
            run('git', 'fetch', '--no-tags', '--depth', '1', self.url,
                f'+refs/heads/{ref}:refs/mod/{ref}', cwd=self.directory)
            revision = run('git', 'rev-parse', f'refs/mod/{ref}', cwd=self.directory)
            sources = self.config['mod_sources']
            paths = [path for path in run('git', 'ls-tree', '-r', '-z', '--name-only', revision,
                                          '--', *sources, cwd=self.directory).split('\0')
                     if path.endswith('.cs') and not {'obj', 'bin'} & set(path.split('/'))]
            blobs = read_blobs(self.directory, [f'{revision}:{path}' for path in paths])
            files = {path: blobs.get(f'{revision}:{path}', '').lstrip('﻿') for path in paths}
            self._indexes[ref] = ModIndex(files, self.config['game_namespace'],
                                          self.config.get('il2cpp_prefix', 'Il2Cpp'),
                                          self.config.get('by_name_reflection_calls', ()),
                                          ref, revision)
        return self._indexes[ref]


class GitHub:
    """The few REST calls the watcher makes, through the authenticated ``gh`` CLI."""

    def __init__(self, repository, api=run):
        self.repository = repository
        self.api = api

    def _pages(self, path):
        pages = json.loads(self.api('gh', 'api', '--paginate', '--slurp', path) or '[]')
        return [item for page in pages for item in page]

    def issues(self):
        return [issue for issue in self._pages(f'repos/{self.repository}/issues?state=all&per_page=100')
                if 'pull_request' not in issue]

    def comments(self, number):
        return self._pages(f'repos/{self.repository}/issues/{number}/comments?per_page=100')

    def pull_for(self, branch):
        owner = self.repository.split('/')[0]
        pulls = json.loads(self.api('gh', 'api', f'repos/{self.repository}/pulls?state=all&per_page=10'
                                    f'&head={quote(owner)}:{quote(branch, safe="")}') or '[]')
        return pulls[0] if pulls else None

    def create_issue(self, item):
        return json.loads(self.api('gh', 'api', f'repos/{self.repository}/issues', '--method', 'POST',
                                   '--input', '-', data=json.dumps(item)) or '{}')

    def issue(self, number):
        return json.loads(self.api('gh', 'api', f'repos/{self.repository}/issues/{number}') or '{}')

    def update_issue(self, number, fields):
        self.api('gh', 'api', f'repos/{self.repository}/issues/{number}', '--method', 'PATCH',
                 '--input', '-', data=json.dumps(fields))

    def close_as_duplicate(self, number, duplicate_of_id):
        fields = {'state': 'closed', 'state_reason': 'duplicate'}
        if duplicate_of_id:
            fields['duplicate_issue_id'] = duplicate_of_id
        try:
            self.update_issue(number, fields)
        except subprocess.CalledProcessError:
            self.update_issue(number, {'state': 'closed'})  # API without duplicate support

    def comment(self, number, body):
        self.api('gh', 'api', f'repos/{self.repository}/issues/{number}/comments', '--method', 'POST',
                 '--input', '-', data=json.dumps({'body': body}))

    def add_labels(self, number, labels):
        self.api('gh', 'api', f'repos/{self.repository}/issues/{number}/labels', '--method', 'POST',
                 '--input', '-', data=json.dumps({'labels': labels}))

    def ensure_labels(self, labels):
        for label in labels:
            try:
                self.api('gh', 'api', f'repos/{self.repository}/labels/{quote(label, safe="")}')
            except subprocess.CalledProcessError:
                self.api('gh', 'api', f'repos/{self.repository}/labels', '--method', 'POST',
                         '-f', f'name={label}',
                         '-f', 'color=d93f0b' if 'break' in label else 'color=1d76db')


def _trusted(config, item):
    return (item.get('user') or {}).get('login') in config.get('trusted_authors', [])


def series_issues(config, issues):
    """Map game version -> the watcher's issue, ignoring copies by untrusted authors."""
    pattern = re.compile(rf'<!-- {MARKER_PREFIX}:{re.escape(config["repository"])}:([0-9.]+) -->')
    result = {}
    for issue in sorted(issues, key=lambda issue: issue['number']):
        match = pattern.search(issue.get('body') or '')
        if match and _trusted(config, issue):
            result.setdefault(match.group(1), issue)
    return result


def legacy_issues(config, issues):
    """Per-build issues from the previous watcher: ``[(issue, branch, revision)]``."""
    if not LEGACY_MARKER_PREFIX:
        return []
    pattern = re.compile(rf'<!-- {re.escape(LEGACY_MARKER_PREFIX)}:{re.escape(config["repository"])}'
                         r':([\w.-]+):([0-9a-f]{7,40}) -->')
    result = []
    for issue in sorted(issues, key=lambda issue: issue['number']):
        match = pattern.search(issue.get('body') or '')
        if match and _trusted(config, issue):
            result.append((issue, match.group(1), match.group(2)))
    return result


def adopt_legacy(legacy, keys):
    """Pick the legacy issue to turn into the version issue for builds ``keys``.

    Returns ``(issue, announced build keys, other open legacy issues)``; the oldest open
    issue is kept so its discussion stays in place.
    """
    matching = [(issue, f'{branch}:{revision}') for issue, branch, revision in legacy
                if f'{branch}:{revision}' in keys]
    if not matching:
        return None, set(), []
    open_issues = [issue for issue, _ in matching if issue.get('state') == 'open']
    keep = (open_issues or [issue for issue, _ in matching])[0]
    others = [issue for issue in open_issues if issue['number'] != keep['number']]
    return keep, {key for _, key in matching}, others


def sync_series(config, update, issue, github, dry_run, log=print):
    """Create or refresh one version's issue. Returns a short action description."""
    labels = issue_labels(config, update)
    title = issue_title(update)
    if issue is None:
        body = _fit(lambda level: render_issue(config, update, level=level), ISSUE_BODY_LIMIT)
        log(json.dumps({'action': 'create', 'title': title, 'labels': labels}))
        if not dry_run:
            if labels:
                github.ensure_labels(labels)
            github.create_issue({'title': title, 'body': body, 'labels': labels})
        return 'created'

    number = issue['number']
    previous = issue.get('body') or ''
    # Builds a legacy issue already announced are not news, so they never reopen.
    breaking_new = any(build.counts[0] for build in update.new if build.key not in update.announced)
    reopen = (issue.get('state') == 'closed' and breaking_new
              and config.get('reopen_on_breaking', True))
    default_branches = _default_branches(config)
    seen_default = any(build.branch in default_branches for build in update.tracked)
    posted = set()
    if not dry_run and update.new:
        for comment in github.comments(number):
            if _trusted(config, comment):
                posted.update(re.findall(rf'<!-- {MARKER_PREFIX}-build:[^\r\n]+? -->',
                                         comment.get('body') or ''))
    # Comments go first and are deduplicated by marker, so a failed body update is retried
    # on the next run without losing or repeating notifications.
    for build in update.new:
        if not comment_worthy(build) or build.key in update.announced:
            continue
        first_default = build.branch in default_branches and not seen_default
        seen_default = seen_default or build.branch in default_branches
        if build_marker(build.branch, build.revision) in posted:
            continue
        body = _fit(lambda level: render_comment(config, update, build, level, reopen and
                                                 build.counts[0] > 0, first_default),
                    ISSUE_BODY_LIMIT)
        log(json.dumps({'action': 'comment', 'issue': number, 'build': build.name,
                        'branch': build.branch}))
        if not dry_run:
            github.comment(number, body)
    if not dry_run:
        # Labels go before the body: the body records the builds as processed, so a failed
        # label call must leave them pending for the next run.
        missing = [label for label in labels if label not in
                   {item.get('name') for item in issue.get('labels', [])}]
        if missing:
            github.ensure_labels(missing)
            github.add_labels(number, missing)
        # Analysis can take minutes; re-read so checklist ticks and notes made meanwhile are
        # kept. The issues API has no conditional update, so a small window remains.
        previous = (github.issue(number) or issue).get('body') or ''
    body = _fit(lambda level: render_issue(config, update, previous, level), ISSUE_BODY_LIMIT)
    if NOTES_END not in body:
        # Truncation cut into the port notes. Writing would lose them, so leave the issue as
        # it is; the builds stay pending and their comments are deduplicated on the rerun.
        log(json.dumps({'action': 'skip-update', 'issue': number,
                        'reason': 'port notes too long to fit the issue body; shorten them'}))
        print(f'warning: issue #{number} not updated: shorten its port notes')
        return 'skipped (port notes too long)'
    fields = {'title': title, 'body': body}
    if reopen:
        fields['state'] = 'open'
    log(json.dumps({'action': 'update', 'issue': number, 'title': title, 'reopen': reopen}))
    if not dry_run:
        github.update_issue(number, fields)
    for old in update.superseded:
        log(json.dumps({'action': 'close superseded', 'issue': old['number'], 'into': number}))
        if not dry_run:
            # Close first: only open legacy issues are retried, so a failed close is retried
            # on the next run and a failed comment is never posted twice.
            github.close_as_duplicate(old['number'], issue.get('id'))
            github.comment(old['number'], f'Consolidated into #{number}, which now tracks every '
                                          f'{update.series} build in one issue and links back here.')
    if update.announced:
        return 'adopted'
    return 'reopened' if reopen else 'updated'


def _branch(config, name):
    settings = config['branches'][name]
    return settings if isinstance(settings, dict) else {'baseline': settings}


def _mod_ref(config, branch):
    """Project branch analysed for an archive branch; '' is the checked-out source."""
    return _branch(config, branch).get('mod_ref', '')


def _baselines(config):
    branches = {name: _branch(config, name)['baseline'] for name in config['branches']}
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


def pending_builds(directory, branch, baseline, builds, inclusive=False):
    """Builds after ``baseline`` (from it, if ``inclusive``) on one branch, oldest first."""
    # A rewritten branch must be investigated instead of silently resetting its baseline.
    run('git', 'merge-base', '--is-ancestor', baseline, f'refs/watch/{branch}', cwd=directory)
    if inclusive:
        full = run('git', 'rev-parse', '--verify', f'{baseline}^{{commit}}', cwd=directory)
        if full not in {build.revision for build in builds}:
            raise SystemExit(f'WATCH_FROM {baseline} is not on the first-parent history of {branch}')
    excluded = f'{baseline}^@' if inclusive else baseline
    wanted = set(run('git', 'rev-list', '--first-parent', f'refs/watch/{branch}', '--not', excluded,
                     cwd=directory).split())
    return [build for build in builds if build.revision in wanted and build.series]


def main():
    config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    configure(config)
    repository = os.environ['GH_REPO']
    dry_run = os.environ.get('WATCH_DRY_RUN', 'true') != 'false'
    replay = bool(os.environ.get('WATCH_FROM', '').strip())
    refresh = os.environ.get('WATCH_REFRESH', 'false') == 'true'
    override = os.environ.get('WATCH_MOD_REF', '').strip()
    if not dry_run and (replay or override):
        raise SystemExit('WATCH_FROM and WATCH_MOD_REF are only allowed for dry runs')
    if refresh and replay:
        raise SystemExit('WATCH_REFRESH re-renders tracked builds; it cannot be combined with '
                         'WATCH_FROM, which replays as if no issue existed')
    branches = _baselines(config)
    report_dir = os.environ.get('WATCH_REPORT_DIR')
    run_url = ''
    if os.environ.get('GITHUB_RUN_ID'):
        run_url = (f'{os.environ.get("GITHUB_SERVER_URL", "https://github.com")}/'
                   f'{repository}/actions/runs/{os.environ["GITHUB_RUN_ID"]}')
    github = GitHub(repository)
    issues = github.issues()
    existing = series_issues(config, issues)
    legacy = legacy_issues(config, issues)
    results = []

    with tempfile.TemporaryDirectory(prefix='s1api-archive-') as archive, \
            tempfile.TemporaryDirectory(prefix='s1api-source-') as source:
        mods = ModSources(config, repository, source)
        run('git', 'init', '--bare', archive)
        histories, pending = {}, {}

        def load(branch):
            if branch not in histories:
                run('git', 'fetch', '--no-tags', f'https://github.com/{config["repository"]}.git',
                    f'+refs/heads/{branch}:refs/watch/{branch}', cwd=archive)
                histories[branch] = history(branch, archive, f'refs/watch/{branch}')
            return histories[branch]

        for branch, baseline in branches.items():
            for build in pending_builds(archive, branch, baseline, load(branch), replay):
                pending.setdefault(build.series, []).append(build)
        if refresh:
            # Refresh only re-renders existing issues. Pending builds stay unrecorded so
            # the next normal run still comments on them and creates missing issues.
            pending = {series: [] for series in existing
                       if any(series_bounds(builds, series) for builds in histories.values())}
        if not replay:
            # An open legacy issue still needs closing even when its version has no new build.
            revisions = {(build.branch, build.revision): build.series
                         for builds in histories.values() for build in builds}
            for old, branch, revision in legacy:
                series = revisions.get((branch, revision))
                if old.get('state') == 'open' and series:
                    pending.setdefault(series, [])

        for series in sorted(pending, key=version_key):
            issue = existing.get(series)
            tracked, announced, superseded, earlier = [], set(), [], []
            if legacy and not replay:
                keys = {build.key for builds in histories.values() for build in builds
                        if build.series == series}
                if issue is None:
                    issue, announced, superseded = adopt_legacy(legacy, keys)
                if issue is not None:
                    earlier = [old for old, branch, revision in legacy
                               if f'{branch}:{revision}' in keys and old['number'] != issue['number']]
                    # Keep closing open legacy issues on later runs, so a failed close is retried.
                    superseded = [old for old in earlier if old.get('state') == 'open']
            if issue is not None and not replay and not announced:
                tracked = parse_state(issue.get('body'))
                if tracked is None:
                    raise SystemExit(f'Issue #{issue["number"]} for {series} has lost its state '
                                     'marker; restore it before rerunning.')
            known = {build.key for build in tracked}
            new = [build for build in pending[series] if build.key not in known]
            if not new and not (refresh and issue) and not superseded:
                continue
            # A branch-filtered run still needs every tracked build's branch to find the newest.
            for build in tracked:
                if build.branch in config['branches']:
                    load(build.branch)
            port = config.get('port_branch', '').format(series=series)
            port = port if mods.branch_exists(port) else ''
            for build in new:
                index = mods.index(override or port or _mod_ref(config, build.branch))
                build.analysis = analyze_range(config, archive, index, build.parent, build.revision)
                build.counts = _impact_counts(build.analysis)
                build.context = Context(config['repository'], build.branch, build.revision,
                                        build.parent, repository, index.revision, index.ref, run_url)
            # The whole-version report follows the branch of the newest build.
            primary = newest_build(tracked + new, histories)
            if primary is None:
                continue
            # End at the newest recorded or new build, not the branch tip: a refresh must
            # not report pending builds it has not recorded.
            anchor, first, _ = series_bounds(histories[primary.branch], series)
            index = mods.index(override or _mod_ref(config, primary.branch))
            anchor_revision = first.parent
            cumulative = analyze_range(config, archive, index, anchor_revision, primary.revision)
            context = Context(config['repository'], primary.branch, primary.revision,
                              anchor_revision, repository, index.revision, index.ref, run_url)
            update = SeriesUpdate(series, new, tracked, cumulative, context,
                                  anchor.label if anchor else '', port,
                                  github.pull_for(port) if port else None, primary,
                                  announced, superseded, earlier)
            # Stage the artifacts first: a failed write leaves the issue untouched for a rerun.
            if report_dir:
                folder = Path(report_dir)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f'{series}.md').write_text(
                    f'# {issue_title(update)}\n\n{render_issue(config, update, level=None)}\n',
                    encoding='utf-8')
                for build in new:
                    (folder / f'{series}-{build.branch}-{build.revision[:12]}.md').write_text(
                        render_comment(config, update, build, level=None) + '\n', encoding='utf-8')
            action = sync_series(config, update, None if replay else issue, github, dry_run)
            results.append((series, action, update))

    summary = ['## Game update watcher', '',
               f'{len(results)} version issue(s) touched; dry run: {dry_run}. '
               'No live-game tests performed.', '']
    if results:
        summary += ['| Version | Action | New builds | Title |', '|---|---|---|---|']
        summary += [f'| {_code(series)} | {action} | '
                    f'{", ".join(_code(b.name) for b in update.new) or "none"} | {issue_title(update)} |'
                    for series, action, update in results]
    text = '\n'.join(summary) + '\n'
    for series, _, update in results:
        section = (f'\n<details><summary>{issue_title(update)}</summary>\n\n'
                   f'{_fit(lambda level: render_issue(config, update, level=level), ISSUE_BODY_LIMIT)}'
                   '\n\n</details>\n')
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
