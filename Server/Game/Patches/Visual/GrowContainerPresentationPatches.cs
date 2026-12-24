using System.Collections.Generic;
using System.Reflection;
using DedicatedServerMod.Server.Game.Patches.Common;
using HarmonyLib;
#if IL2CPP
using GrowContainerType = Il2CppScheduleOne.Growing.GrowContainer;
#else
using GrowContainerType = ScheduleOne.Growing.GrowContainer;
#endif

namespace DedicatedServerMod.Server.Game.Patches.Visual
{
    /// <summary>
    /// Skips grow-container soil mesh and material refreshes on dedicated headless servers.
    /// Authoritative soil state still changes and replicates; only server-local presentation work is bypassed.
    /// </summary>
    /// <remarks>
    /// Game 0.4.8 split the former <c>RefreshSoilVisuals</c> into <c>RefreshSoilTransform</c> and
    /// <c>RefreshSoilMaterial</c>, so both are skipped.
    /// </remarks>
    [HarmonyPatch]
    internal static class GrowContainerPresentationPatches
    {
        [HarmonyTargetMethods]
        private static IEnumerable<MethodBase> TargetMethods()
        {
            yield return AccessTools.Method(typeof(GrowContainerType), "RefreshSoilTransform");
            yield return AccessTools.Method(typeof(GrowContainerType), "RefreshSoilMaterial");
        }

        private static bool Prefix()
        {
            return !DedicatedServerPatchCommon.IsDedicatedHeadlessServer();
        }
    }
}
