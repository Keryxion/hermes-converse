# Profile selection on one listener

Status: design for review only. Darrell's spec review and separate implementation authorization are required. This does not change the current protocol or authorize deployment. It follows [iOS server switching](https://github.com/Keryxion/arya-ios/pull/193); that picker switches configured servers, not profiles on one listener.

## Goal

A client connected to one listener can choose an authorized Hermes profile and talk to that profile without configuring another listener. A profile is not an assistant or device name. A selection must be confirmed by the server before the client treats it as active. Existing clients without profile selection continue to reach the listener's existing profile.

Profile selection must not mix conversations, replay cursors, model state, device settings, credentials or late events between profiles. Switching back returns to the selected profile's existing conversation, not a new conversation. No speech or message is automatically resent to another profile. An unavailable, unknown or unauthorized selection fails visibly and does not silently fall back to a different profile.

Authorization must be checked for the selected profile, including discovery if offered, and must cover voice turns, commands, wake models and associated controls. A profile name is not authorization. Existing profile credentials, onboarding and revocation are profile-local; sharing a listener does not by itself grant access to other profiles. This is a requirement to design and verify, not a claim that profiles are security sandboxes: Hermes tools may access resources allowed to their host process.

## Decisions for Darrell before the contract is finalized

1. Is a single listener with a reconnect to select a profile sufficient, or must the same WebSocket switch profiles without reconnecting? If switching during a turn, should the client ask first, and should the old turn continue or be cancelled? Define ownership and late-frame fencing for the chosen behavior.
2. Should the client discover only profiles it is authorized to use, or should users enter profile identifiers? Which profile, if any, is selected on first connection or after a saved profile disappears?
3. Should each profile keep its own key or OAuth enrollment, or should an explicitly authorized credential grant access to multiple profiles? Define grant, revocation, enumeration and failure behavior before choosing a protocol. Never treat access to the listener as access to every profile.
4. What should happen to existing iOS server entries, Keychain credentials, current conversations and archives when adopting this feature? Decide migration and selection persistence explicitly; do not assume existing data can be discarded.

## Implementation acceptance after approval

Test two profiles with distinct state and credentials: selection and switch-back, reconnect, concurrent devices, active reply and late frames, and unavailable or removed profiles. Verify no cross-profile transcript, cursor, device or model contamination and no automatic resend. Exercise unauthorized selection and discovery, credential revocation, onboarding and wake-model/control access against the chosen authorization contract. Test legacy clients, upgrade/migration and rollback against the agreed compatibility decision. Test the actual supported isolation boundary and report limitations rather than asserting host-level isolation.

## Current boundary

On current main the listener owns one profile: `start.profile` is rejected, and no profile-prefixed Converse route exists (`specs/server.md`). The route verifies a profile API key through the listener's API server or validates its profile-local voice credential; device identity storage is profile-scoped. This is not an implemented multi-profile router. The open [Converse #220](https://github.com/Keryxion/hermes-converse/pull/220) proposes changes to socket lifetime and replay and must be reconciled before specifying switch semantics; it is not current behavior.
