using System;
using System.Collections;
using HarmonyLib;
#if IL2CPP
using Il2CppInterop.Runtime;
using Il2CppScheduleOne.Law;
using Il2CppScheduleOne.PlayerScripts;
using Il2CppScheduleOne.Police;
using Il2CppScheduleOne.Vision;
#else
using ScheduleOne.Law;
using ScheduleOne.PlayerScripts;
using ScheduleOne.Police;
using ScheduleOne.Vision;
#endif
using DedicatedServerMod.Utils;

namespace DedicatedServerMod.Client.Patches
{
    /// <summary>
    /// Reconciles local police-related presentation state that vanilla only updates on the owner-authoritative path.
    /// Dedicated servers can advance pursuit state for remote-owned players without replaying these client-side side effects.
    /// </summary>
    [HarmonyPatch]
    internal static class PolicePatches
    {
#if !IL2CPP
        // The publicizer exposes both the event and its backing field as onPursuitLevelChange,
        // so Mono reads the delegate through a field ref instead of the ambiguous member name.
        private static readonly AccessTools.FieldRef<PlayerCrimeData, Action<EPursuitLevel, EPursuitLevel>> PursuitLevelChangeField =
            AccessTools.FieldRefAccess<PlayerCrimeData, Action<EPursuitLevel, EPursuitLevel>>("onPursuitLevelChange");
#endif

        private static int _vanillaPursuitTransitionDepth;

        internal static void Initialize()
        {
            DebugLog.StartupDebug("Police patches initialized");
        }

        [HarmonyPatch(typeof(VisionCone), nameof(VisionCone.EventFullyNoticed))]
        [HarmonyPrefix]
        private static bool VisionConeEventFullyNoticedPrefix(VisionCone __instance, VisionEvent _event)
        {
            try
            {
                if (!ShouldSuppressPoliceVisibleNotice(__instance, _event))
                {
                    return true;
                }

                if (Traverse.Create(__instance).Field("activeVisionEvents").GetValue() is IList activeVisionEvents)
                {
                    activeVisionEvents.Remove(_event);
                }

                if (__instance.QuestionMarkPopup != null)
                {
                    __instance.QuestionMarkPopup.enabled = false;
                }

                if (__instance.ExclamationPointPopup != null)
                {
                    __instance.ExclamationPointPopup.enabled = false;
                }

                return false;
            }
            catch (Exception ex)
            {
                DebugLog.Warning($"PolicePatches: Failed to filter police visible notice: {ex.Message}");
                return true;
            }
        }

        [HarmonyPatch(typeof(PlayerCrimeData), "Update")]
        [HarmonyPostfix]
        private static void PlayerCrimeDataUpdatePostfix(PlayerCrimeData __instance)
        {
            try
            {
                if (!DedicatedRuntimeContext.IsActive
                    || !FishNet.InstanceFinder.IsClient
                    || __instance?._player == null
                    || !__instance._player.IsOwner)
                {
                    return;
                }

                ReconcileWantedState(__instance);
            }
            catch (Exception ex)
            {
                DebugLog.Warning($"PolicePatches: Failed to reconcile pursuit state: {ex.Message}");
            }
        }

        [HarmonyPatch(typeof(PlayerCrimeData), nameof(PlayerCrimeData.SetPursuitLevel))]
        [HarmonyPrefix]
        private static void PlayerCrimeDataSetPursuitLevelPrefix(PlayerCrimeData __instance)
        {
            if (IsLocalClientCrimeData(__instance))
            {
                _vanillaPursuitTransitionDepth++;
            }
        }

        [HarmonyPatch(typeof(PlayerCrimeData), nameof(PlayerCrimeData.SetPursuitLevel))]
        [HarmonyPostfix]
        private static void PlayerCrimeDataSetPursuitLevelPostfix(PlayerCrimeData __instance)
        {
            if (IsLocalClientCrimeData(__instance) && _vanillaPursuitTransitionDepth > 0)
            {
                _vanillaPursuitTransitionDepth--;
            }
        }

        [HarmonyPatch(
            typeof(PlayerCrimeData),
            "SyncAccessor_<CurrentPursuitLevel>k__BackingField",
            MethodType.Setter)]
        [HarmonyPrefix]
        private static void PlayerCrimeDataPursuitSyncAccessorPrefix(
            PlayerCrimeData __instance,
            out EPursuitLevel __state)
        {
            __state = __instance != null
                ? __instance.CurrentPursuitLevel
                : EPursuitLevel.None;
        }

        [HarmonyPatch(
            typeof(PlayerCrimeData),
            "SyncAccessor_<CurrentPursuitLevel>k__BackingField",
            MethodType.Setter)]
        [HarmonyPostfix]
        private static void PlayerCrimeDataPursuitSyncAccessorPostfix(
            PlayerCrimeData __instance,
            EPursuitLevel __state)
        {
            if (_vanillaPursuitTransitionDepth != 0 || !IsLocalClientCrimeData(__instance))
            {
                return;
            }

            EPursuitLevel currentLevel = __instance.CurrentPursuitLevel;
            if (__state == currentLevel)
            {
                return;
            }

            ApplyLocalPursuitTransition(__instance, __state, currentLevel);
        }

        private static bool IsLocalClientCrimeData(PlayerCrimeData crimeData)
        {
            return DedicatedRuntimeContext.IsActive
                && FishNet.InstanceFinder.IsClient
                && crimeData?._player != null
                && crimeData._player.IsOwner;
        }

        private static void ApplyLocalPursuitTransition(
            PlayerCrimeData crimeData,
            EPursuitLevel previousLevel,
            EPursuitLevel currentLevel)
        {
            if (currentLevel != EPursuitLevel.None)
            {
                crimeData.BodySearchPending = false;
            }

            if (previousLevel == EPursuitLevel.None
                && currentLevel != EPursuitLevel.None)
            {
                crimeData.TimeSincePursuitStart = 0f;
                crimeData.TimeSinceSighted = 0f;
            }

            if (previousLevel != EPursuitLevel.None
                && currentLevel == EPursuitLevel.None)
            {
                crimeData.ClearCrimes();
            }

            crimeData.CurrentPursuitLevelDuration = 0f;
#if IL2CPP
            crimeData.onPursuitLevelChange?.Invoke(previousLevel, currentLevel);
#else
            PursuitLevelChangeField(crimeData)?.Invoke(previousLevel, currentLevel);
#endif
            ReconcileWantedState(crimeData);
            DebugLog.Debug(
                $"PolicePatches: Replayed local pursuit transition {previousLevel} -> {currentLevel}.");
        }

        private static void ReconcileWantedState(PlayerCrimeData crimeData)
        {
            if (crimeData._player.VisualState == null)
            {
                return;
            }

            bool shouldHaveWantedState = crimeData.CurrentPursuitLevel != EPursuitLevel.None;
            bool hasWantedState = crimeData._player.VisualState.GetState("Wanted") != null;
            if (shouldHaveWantedState == hasWantedState)
            {
                return;
            }

            if (shouldHaveWantedState)
            {
                crimeData._player.VisualState.ApplyState("Wanted", EVisualState.Wanted);
            }
            else
            {
                crimeData._player.VisualState.RemoveState("Wanted");
            }

            DebugLog.Debug($"PolicePatches: Reconciled local wanted state to pursuit level {crimeData.CurrentPursuitLevel}.");
        }

        private static bool ShouldSuppressPoliceVisibleNotice(VisionCone visionCone, VisionEvent visionEvent)
        {
            Player localPlayer = Player.Local;
            Player targetPlayer = TryGetTargetPlayer(visionEvent);
            if (!DedicatedRuntimeContext.IsActive
                || !FishNet.InstanceFinder.IsClient
                || visionCone == null
                || visionEvent?.Target == null
                || visionEvent.State == null
                || localPlayer == null
                || localPlayer.CrimeData == null
                || targetPlayer == null
                || targetPlayer != localPlayer
                || visionEvent.State.state != EVisualState.Visible
                || localPlayer.CrimeData.CurrentPursuitLevel != EPursuitLevel.None
                || localPlayer.CrimeData.BodySearchPending
                || localPlayer.IsArrested)
            {
                return false;
            }

            return UnityComponentAccess.GetComponentInParent<PoliceOfficer>(visionCone) != null;
        }

        private static Player TryGetTargetPlayer(VisionEvent visionEvent)
        {
#if IL2CPP
            object target = visionEvent?.Target;
            if (target is Il2CppSystem.Object targetObject)
            {
                return targetObject.TryCast<Player>();
            }

            return null;
#else
            return visionEvent?.Target as Player;
#endif
        }
    }
}
