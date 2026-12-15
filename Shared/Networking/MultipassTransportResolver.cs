using System.Text;
#if IL2CPP
using Il2CppFishNet.Transporting;
using Il2CppFishNet.Transporting.Multipass;
#else
using FishNet.Transporting;
using FishNet.Transporting.Multipass;
#endif

namespace DedicatedServerMod.Shared.Networking
{
    /// <summary>
    /// Resolves the Multipass transport component from the active FishNet transport graph.
    /// </summary>
    internal static class MultipassTransportResolver
    {
        // Game 0.4.8 adds a Unity Relay transport to Multipass for join-code sessions.
        private const string RelayTransportTypeName = "FishNet.Transporting.UTP.UnityTransport";

        /// <summary>
        /// Returns whether the transport is the Unity Relay transport, which can only start after a relay
        /// allocation and therefore stops immediately when started on a dedicated server.
        /// </summary>
        internal static bool IsRelayTransport(Transport transport)
        {
            if (transport == null)
            {
                return false;
            }

#if IL2CPP
            string typeName = transport.GetIl2CppType()?.FullName;
#else
            string typeName = transport.GetType().FullName;
#endif
            return string.Equals(typeName, RelayTransportTypeName, System.StringComparison.Ordinal);
        }

        internal static bool TryResolve(Transport transport, out Multipass multipass)
        {
            multipass = transport as Multipass;
            if (multipass != null)
            {
                return true;
            }

            if (transport?.gameObject == null)
            {
                return false;
            }

            multipass = transport.gameObject.GetComponent<Multipass>();
            return multipass != null;
        }

        internal static string Describe(Transport transport)
        {
            if (transport == null)
            {
                return "Active transport: <null>";
            }

            StringBuilder builder = new StringBuilder();
            builder.Append("Active transport: ").Append(transport.GetType().FullName ?? transport.GetType().Name);

            if (transport.gameObject == null)
            {
                builder.Append(" | GameObject: <null>");
                return builder.ToString();
            }

            builder.Append(" | GameObject: ").Append(transport.gameObject.name);

            Transport[] attachedTransports = transport.gameObject.GetComponents<Transport>();
            if (attachedTransports.Length == 0)
            {
                builder.Append(" | Attached transports: <none>");
                return builder.ToString();
            }

            builder.Append(" | Attached transports: ");
            for (int i = 0; i < attachedTransports.Length; i++)
            {
                if (i > 0)
                {
                    builder.Append(", ");
                }

                Transport attachedTransport = attachedTransports[i];
                builder.Append(attachedTransport?.GetType().Name ?? "<null>");
            }

            return builder.ToString();
        }
    }
}
