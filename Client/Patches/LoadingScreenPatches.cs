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
    /// Holds the loading screen open until dedicated-server authentication and mod verification complete.
    /// </summary>
    [HarmonyPatch]
    internal static class LoadingScreenPatches
    {
        private const string HoldStatusText = "Verifying server requirements...";

        internal static void Initialize()
        {
            DebugLog.StartupDebug("LoadingScreen patches initialized (using attribute-based patching)");
        }

        /// <summary>
        /// Replaces the status line while the screen is held open.
        /// </summary>
        /// <remarks>
        /// Game 0.4.8 moved the status text to the private <c>LoadingScreen.GetLoadStatusText</c>, which only
        /// <c>Update</c> calls. Patching <c>Update</c> instead keeps the override working on IL2CPP even if
        /// the private helper is inlined there.
        /// </remarks>
        [HarmonyPatch(typeof(LoadingScreen), "Update")]
        [HarmonyPostfix]
        private static void UpdatePostfix(LoadingScreen __instance)
        {
            if (!ShouldHoldLoadingScreen() || __instance == null || !__instance.IsOpen || __instance.LoadStatusLabel == null)
            {
                return;
            }

            __instance.LoadStatusLabel.text = HoldStatusText;
        }

        [HarmonyPatch(typeof(LoadingScreen), nameof(LoadingScreen.Close))]
        [HarmonyPrefix]
        private static bool ClosePrefix()
        {
            bool shouldHold = ShouldHoldLoadingScreen();
            if (shouldHold)
            {
                DebugLog.Debug("Holding loading screen open until dedicated join verification completes");
            }

            return !shouldHold;
        }

        private static bool ShouldHoldLoadingScreen()
        {
            return Core.ClientBootstrap.Instance?.ConnectionManager?.ShouldBlockLoadingScreenClose ?? false;
        }
    }
}
