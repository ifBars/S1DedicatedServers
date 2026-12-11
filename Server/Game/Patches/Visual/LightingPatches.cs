using DedicatedServerMod.Server.Game.Patches.Common;
using HarmonyLib;
#if IL2CPP
using OptimizedLightType = Il2CppScheduleOne.DevUtilities.OptimizedLight;
using ReflectionProbeManagerType = Il2CppScheduleOne.Reflections.ReflectionProbeManager;
using BlinkingLightType = Il2CppScheduleOne.Lighting.BlinkingLight;
using FlickeringLightType = Il2CppScheduleOne.Lighting.FlickeringLight;
using PoliceLightType = Il2CppScheduleOne.Lighting.PoliceLight;
using ReflectionProbeUpdaterType = Il2CppScheduleOne.Lighting.ReflectionProbeUpdater;
#else
using OptimizedLightType = ScheduleOne.DevUtilities.OptimizedLight;
using ReflectionProbeManagerType = ScheduleOne.Reflections.ReflectionProbeManager;
using BlinkingLightType = ScheduleOne.Lighting.BlinkingLight;
using FlickeringLightType = ScheduleOne.Lighting.FlickeringLight;
using PoliceLightType = ScheduleOne.Lighting.PoliceLight;
using ReflectionProbeUpdaterType = ScheduleOne.Lighting.ReflectionProbeUpdater;
#endif

namespace DedicatedServerMod.Server.Game.Patches.Visual
{
    /// <summary>
    /// Disables beta reflection blending, which requires compute shaders unavailable in headless mode.
    /// </summary>
    [HarmonyPatch(typeof(ReflectionProbeManagerType), "Start")]
    internal static class ReflectionProbeManagerStartPatches
    {
        private static bool Prefix(ReflectionProbeManagerType __instance)
        {
            if (!DedicatedServerPatchCommon.IsDedicatedHeadlessServer())
            {
                return true;
            }

            __instance.enabled = false;
            return false;
        }
    }

    /// <summary>
    /// Avoids registering camera-driven light culling on a host without a rendered view.
    /// </summary>
    [HarmonyPatch(typeof(OptimizedLightType), "Start")]
    internal static class OptimizedLightStartPatches
    {
        private static bool Prefix()
        {
            return !DedicatedServerPatchCommon.IsDedicatedHeadlessServer();
        }
    }

    /// <summary>
    /// Disables decorative flickering-light animation on dedicated headless servers.
    /// </summary>
    [HarmonyPatch(typeof(FlickeringLightType), "Start")]
    internal static class FlickeringLightStartPatches
    {
        private static void Postfix(FlickeringLightType __instance)
        {
            if (!DedicatedServerPatchCommon.IsDedicatedHeadlessServer() || __instance == null)
            {
                return;
            }

            __instance.enabled = false;
        }
    }

    /// <summary>
    /// Disables decorative blinking-light animation on dedicated headless servers.
    /// </summary>
    [HarmonyPatch(typeof(BlinkingLightType), "Awake")]
    internal static class BlinkingLightAwakePatches
    {
        private static void Postfix(BlinkingLightType __instance)
        {
            if (!DedicatedServerPatchCommon.IsDedicatedHeadlessServer() || __instance == null)
            {
                return;
            }

            __instance.enabled = false;
        }
    }

    /// <summary>
    /// Disables police light cycling and siren-driven visual updates on dedicated headless servers.
    /// </summary>
    /// <remarks>
    /// Vehicle pursuits write <c>PoliceLight.IsOn</c> directly, and <c>Update</c> starts the siren and light
    /// cycle from it, so the component is switched off there. The former <c>SetIsOn</c> target is a one-line
    /// setter that IL2CPP folds into a native body shared with over 100 unrelated methods, so it must not be
    /// detoured. <c>IsOn</c> keeps the value pursuit logic sets; only server-local presentation stops.
    /// </remarks>
    [HarmonyPatch(typeof(PoliceLightType), "Update")]
    internal static class PoliceLightUpdatePatches
    {
        private static bool Prefix(PoliceLightType __instance)
        {
            if (!DedicatedServerPatchCommon.IsDedicatedHeadlessServer() || __instance == null)
            {
                return true;
            }

            __instance.enabled = false;
            return false;
        }
    }

    /// <summary>
    /// Disables reflection probe refresh scheduling on dedicated headless servers.
    /// </summary>
    [HarmonyPatch(typeof(ReflectionProbeUpdaterType), "Start")]
    internal static class ReflectionProbeUpdaterStartPatches
    {
        private static bool Prefix(ReflectionProbeUpdaterType __instance)
        {
            if (!DedicatedServerPatchCommon.IsDedicatedHeadlessServer() || __instance == null)
            {
                return true;
            }

            __instance.enabled = false;
            return false;
        }
    }
}
