using System;
using System.Reflection;
using DedicatedServerMod.Shared;
using DedicatedServerMod.Shared.Networking;
using DedicatedServerMod.Utils;
#if IL2CPP
using Il2CppFishNet;
#else
using FishNet;
#endif
using HarmonyLib;
using MelonLoader;
#if IL2CPP
using Il2CppScheduleOne;
using Il2CppScheduleOne.DevUtilities;
using Il2CppScheduleOne.PlayerScripts;
using Il2CppScheduleOne.UI;
using TMPInputField = Il2CppTMPro.TMP_InputField;
#else
using ScheduleOne;
using ScheduleOne.DevUtilities;
using ScheduleOne.PlayerScripts;
using ScheduleOne.UI;
using TMPInputField = TMPro.TMP_InputField;
#endif
using UnityEngine;

namespace DedicatedServerMod.Client.Managers
{
    /// <summary>
    /// Handles client-side console access for admin/operator players on dedicated servers.
    /// Patches ConsoleUI to allow admin players to open and use the console.
    /// </summary>
    public sealed class ClientConsoleManager
    {
        private const string CurrentConsoleEnabledPropertyName = "IsConsoleEnabled";
        private const string LegacyConsoleEnabledPropertyName = "IS_CONSOLE_ENABLED";

        private HarmonyLib.Harmony harmony;

        internal ClientConsoleManager()
        {
        }

        internal void Initialize()
        {
            try
            {
                // Initialize admin status manager
                AdminStatusManager.Initialize();
                
                harmony = new HarmonyLib.Harmony("DedicatedServerMod.ClientConsoleManager");
                ApplyConsolePatches();
                
                DebugLog.StartupDebug("ClientConsoleManager initialized");
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Failed to initialize ClientConsoleManager", ex);
            }
        }

        /// <summary>
        /// Apply console-related Harmony patches
        /// </summary>
        private void ApplyConsolePatches()
        {
            try
            {
                // Patch the ConsoleUI enabled property getter.
                PatchConsoleEnabled();
                
                // Patch ConsoleUI.Open method
                PatchConsoleOpen();
                
                // Patch Console.SubmitCommand to ensure client admin permissions are checked
                PatchConsoleSubmitCommand();

                // Hook client console submit to send to server via custom messaging as well
                // so servers without our Console.SubmitCommand server patch can still receive text.
                
                DebugLog.StartupDebug("Console patches applied successfully");
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Failed to apply console patches", ex);
            }
        }

        /// <summary>
        /// Patches ConsoleUI.IsConsoleEnabled or the legacy ConsoleUI.IS_CONSOLE_ENABLED property
        /// to allow admin access.
        /// </summary>
        private void PatchConsoleEnabled()
        {
            var consoleUIType = typeof(ConsoleUI);
            var consoleEnabledProperty = consoleUIType.GetProperty(CurrentConsoleEnabledPropertyName,
                BindingFlags.Public | BindingFlags.Instance) ??
                consoleUIType.GetProperty(LegacyConsoleEnabledPropertyName,
                    BindingFlags.Public | BindingFlags.Instance);
            
            if (consoleEnabledProperty?.GetGetMethod() != null)
            {
                var prefixMethod = typeof(ClientConsoleManager).GetMethod(nameof(ConsoleEnabledPrefix), 
                    BindingFlags.Static | BindingFlags.NonPublic);
                harmony.Patch(consoleEnabledProperty.GetGetMethod(), new HarmonyMethod(prefixMethod));
                DebugLog.StartupDebug($"Patched ConsoleUI.{consoleEnabledProperty.Name}");
            }
            else
            {
                DebugLog.Error($"Could not find ConsoleUI.{CurrentConsoleEnabledPropertyName} or " +
                    $"ConsoleUI.{LegacyConsoleEnabledPropertyName} property");
            }
        }

        /// <summary>
        /// Patches ConsoleUI.Open to enforce console access and to allow permitted players to open the console.
        /// </summary>
        private void PatchConsoleOpen()
        {
            var openMethod = typeof(ConsoleUI).GetMethod(nameof(ConsoleUI.Open),
                BindingFlags.Public | BindingFlags.Instance);

            if (openMethod != null)
            {
                var prefixMethod = typeof(ClientConsoleManager).GetMethod(nameof(ConsoleOpenPrefix),
                    BindingFlags.Static | BindingFlags.NonPublic);
                var postfixMethod = typeof(ClientConsoleManager).GetMethod(nameof(ConsoleOpenPostfix),
                    BindingFlags.Static | BindingFlags.NonPublic);
                harmony.Patch(openMethod, new HarmonyMethod(prefixMethod), new HarmonyMethod(postfixMethod));
                DebugLog.StartupDebug("Patched ConsoleUI.Open");
            }
            else
            {
                DebugLog.Error("Could not find ConsoleUI.Open method");
            }
        }

        /// <summary>
        /// Patch Console.SubmitCommand for client-side validation
        /// </summary>
        private void PatchConsoleSubmitCommand()
        {
            var consoleType = typeof(ScheduleOne.Console);
            var submitCommandMethod = consoleType.GetMethod("SubmitCommand", 
                BindingFlags.Public | BindingFlags.Static, null, new Type[] { typeof(string) }, null);
            
            if (submitCommandMethod != null)
            {
                var prefixMethod = typeof(ClientConsoleManager).GetMethod(nameof(ConsoleSubmitCommandPrefix), 
                    BindingFlags.Static | BindingFlags.NonPublic);
                harmony.Patch(submitCommandMethod, new HarmonyMethod(prefixMethod));
                DebugLog.StartupDebug("Patched Console.SubmitCommand for client validation");
            }
            else
            {
                DebugLog.Error("Could not find Console.SubmitCommand method");
            }
        }

        #region Harmony Prefix Methods

        /// <summary>
        /// Harmony prefix for ConsoleUI.IsConsoleEnabled or the legacy
        /// ConsoleUI.IS_CONSOLE_ENABLED property.
        /// Allows admin/operator players to access console on dedicated servers
        /// </summary>
        private static bool ConsoleEnabledPrefix(ConsoleUI __instance, ref bool __result)
        {
            try
            {
                // On dedicated servers, allow console UI for all clients; server will enforce per-command permissions
                if (DedicatedRuntimeContext.IsActive && InstanceFinder.IsClient && !InstanceFinder.IsHost)
                {
                    __result = AdminStatusManager.CanOpenConsole();
                    return false; // Skip original method
                }

                // Let original method run for hosts or offline
                return true;
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Error in ConsoleEnabled patch", ex);
                return true; // Let original method run as fallback
            }
        }

        /// <summary>
        /// Harmony prefix for ConsoleUI.Open. Keeps the console closed on dedicated servers when the latest
        /// permission snapshot does not allow opening it.
        /// </summary>
        private static bool ConsoleOpenPrefix()
        {
            try
            {
                if (!IsDedicatedClient())
                {
                    return true; // Let original method run for hosts or offline
                }

                if (!AdminStatusManager.CanOpenConsole())
                {
                    DebugLog.Warning("Console open rejected by latest permission snapshot");
                    return false;
                }

                DebugLog.Debug($"Opening console on dedicated server ({AdminStatusManager.GetPermissionInfo()})");
                return true;
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Error in ConsoleOpen prefix", ex);
                return true; // Let original method run as fallback
            }
        }

        /// <summary>
        /// Harmony postfix for ConsoleUI.Open. Opens the console for permitted dedicated-server clients when the
        /// game's own method left it closed, as its host check does for remote clients.
        /// </summary>
        /// <remarks>
        /// Since 0.4.9 the console has a <c>MonoState</c>. It is pushed here because closing stays with the game's
        /// own <c>Close</c>, which leaves that state and resets the UI from there.
        /// </remarks>
        private static void ConsoleOpenPostfix(ConsoleUI __instance)
        {
            try
            {
                if (!IsDedicatedClient() || !AdminStatusManager.CanOpenConsole())
                {
                    return;
                }

                var canvas = __instance.canvas;
                var container = __instance.Container;
                var inputField = __instance.InputField;
                if (canvas == null || container == null || inputField == null || canvas.enabled)
                {
                    return;
                }

                __instance.State.PushToDefaultParent();
                ConsoleUI.OpenedInstance = __instance;
                canvas.enabled = true;
                container.SetActive(true);
                inputField.SetTextWithoutNotify("");
                PlayerSingleton<PlayerCamera>.Instance.AddActiveUIElement(__instance.name);
                GameInput.IsTyping = true;

                // Focus the input field
                MelonCoroutines.Start(FocusInputField(inputField));
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Error in ConsoleOpen postfix", ex);
            }
        }

        /// <summary>
        /// Harmony prefix for Console.SubmitCommand (string version)
        /// Provides client-side command validation for admin players
        /// </summary>
        private static bool ConsoleSubmitCommandPrefix(string args)
        {
            try
            {
                // On dedicated servers, route all commands to server for centralized validation and execution
                if (DedicatedRuntimeContext.IsActive && InstanceFinder.IsClient && !InstanceFinder.IsHost)
                {
                    string commandWord = ExtractCommandWord(args);
                    if (!string.IsNullOrWhiteSpace(commandWord) && !AdminStatusManager.CanUseCommand(commandWord))
                    {
                        ScheduleOne.Console.LogCommandError($"You do not have permission to use '{commandWord}'.");
                        return false;
                    }

                    DebugLog.Debug($"Submitting command to server: {args}");
                    CustomMessaging.SendToServer("admin_console", args);
                    return false; // Prevent local execution to avoid duplication; server will handle and relay if needed
                }

                return true; // Let original method handle the command when hosting/offline
            }
            catch (Exception ex)
            {
                DebugLog.Error($"Error in ConsoleSubmitCommand patch: {ex}");
                return true; // Let original method run as fallback
            }
        }

        #endregion

        #region Helper Methods

        /// <summary>
        /// Gets whether this process is a remote client connected to a dedicated server.
        /// </summary>
        private static bool IsDedicatedClient()
        {
            return DedicatedRuntimeContext.IsActive && InstanceFinder.IsClient && !InstanceFinder.IsHost;
        }

        /// <summary>
        /// Coroutine to focus the input field after a frame delay
        /// </summary>
        private static System.Collections.IEnumerator FocusInputField(TMPInputField inputField)
        {
            yield return null;
            var eventSystem = UnityEngine.EventSystems.EventSystem.current;
            if (inputField == null || !inputField.gameObject.activeInHierarchy || eventSystem == null)
            {
                yield break;
            }

            // Clearing an already-selected console field invokes ConsoleUI.Deselect and closes it.
            eventSystem.SetSelectedGameObject(inputField.gameObject);
            inputField.ActivateInputField();
        }

        private static string ExtractCommandWord(string rawInput)
        {
            if (string.IsNullOrWhiteSpace(rawInput))
            {
                return string.Empty;
            }

            string trimmed = rawInput.Trim();
            int firstWhitespace = trimmed.IndexOfAny(new[] { ' ', '\t' });
            return firstWhitespace >= 0
                ? trimmed.Substring(0, firstWhitespace).Trim().ToLowerInvariant()
                : trimmed.ToLowerInvariant();
        }

        /// <summary>
        /// Invalidate the admin status cache (call when player status might have changed)
        /// </summary>
        internal static void InvalidateAdminCache()
        {
            AdminStatusManager.InvalidateCache();
        }

        /// <summary>
        /// Clear admin cache (call when disconnecting)
        /// </summary>
        internal static void ClearAdminCache()
        {
            AdminStatusManager.ClearCache();
        }

        #endregion
    }
}
