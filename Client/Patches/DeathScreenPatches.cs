using HarmonyLib;
using DedicatedServerMod.Utils;
#if IL2CPP
using Il2CppScheduleOne.UI;
#else
using ScheduleOne.UI;
#endif

namespace DedicatedServerMod.Client.Patches
{
    /// <summary>
    /// Offers the native multiplayer respawn option on the death screen for dedicated-server clients.
    /// </summary>
    /// <remarks>
    /// The native death screen decides between "Respawn" and "Load save" from Steam lobby membership. Dedicated-server
    /// clients join over the network without a Steam lobby, so the game treats them as single-player and only offers
    /// "Load save", which exits to the menu and disconnects the player. The respawn path itself is already networked
    /// (<c>PlayerHealth.SendRevive</c>), so this patch only corrects which button is shown.
    /// </remarks>
    [HarmonyPatch]
    internal static class DeathScreenPatches
    {
        internal static void Initialize()
        {
            DebugLog.StartupDebug("Death screen patches initialized");
        }

        /// <summary>
        /// Replaces the single-player "Load save" option with "Respawn" after the native death screen opens.
        /// </summary>
        /// <remarks>
        /// Patches <c>Open</c> instead of the private <c>CanRespawn</c>/<c>CanLoadSave</c> helpers because IL2CPP builds
        /// may inline those small methods. The buttons stay non-interactable until the native open animation finishes,
        /// so the corrected state is in place before the player can choose.
        /// </remarks>
        [HarmonyPatch(typeof(DeathScreen), nameof(DeathScreen.Open))]
        [HarmonyPostfix]
        private static void OpenPostfix(DeathScreen __instance)
        {
            if (!IsDedicatedServerSession() || __instance == null)
            {
                return;
            }

            if (__instance.respawnButton != null)
            {
                __instance.respawnButton.gameObject.SetActive(true);
            }

            if (__instance.loadSaveButton != null)
            {
                __instance.loadSaveButton.gameObject.SetActive(false);
            }
        }

        private static bool IsDedicatedServerSession()
        {
            return Core.ClientBootstrap.Instance?.ConnectionManager?.IsConnectedToDedicatedServer ?? false;
        }
    }
}
