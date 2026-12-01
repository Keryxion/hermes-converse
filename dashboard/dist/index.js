(function () {
  "use strict";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  const h = SDK.React.createElement;
  const { useState, useEffect, useCallback } = SDK.hooks;
  const { Card, CardHeader, CardTitle, CardContent, Button, Input, Label } = SDK.components;
  const API = "/api/plugins/hermes-converse";
  const json = (method, body) => ({ method, headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });

  function LoginConsent({ handle }) {
    const [request, setRequest] = useState(null);
    const [error, setError] = useState("");
    const [busy, setBusy] = useState(false);
    useEffect(() => {
      let active = true;
      SDK.fetchJSON(API + "/login/request", json("POST", { handle }))
        .then(value => { if (active) setRequest(value); })
        .catch(e => { if (active) setError(e.message); });
      return () => { active = false; };
    }, [handle]);
    const decide = async approved => {
      setBusy(true);
      try {
        const result = await SDK.fetchJSON(API + "/login/decision", json("POST", { handle, approved }));
        window.location.replace(result.location);
      } catch (e) {
        setError(e.message);
        setBusy(false);
      }
    };
    return h(Card, null,
      h(CardHeader, null, h(CardTitle, null, request ? "Connect " + request.client : "Connect to Hermes")),
      h(CardContent, { className: "flex flex-col gap-3" },
        request && h("p", null, request.client + " requests voice access to this profile, including commands and tools. " +
          "You will return to " + request.redirect_uri + "."),
        request && h("div", { className: "flex gap-2" },
          h(Button, { disabled: busy, onClick: () => decide(true) }, "Approve"),
          h(Button, { variant: "outline", disabled: busy, onClick: () => decide(false) }, "Deny")),
        error && h("p", { role: "alert" }, error)));
  }

  function VoiceDevices() {
    const handle = new URLSearchParams(window.location.search).get("login");
    return handle ? h(LoginConsent, { key: handle, handle }) : h(DeviceCodes);
  }

  function DeviceCodes() {
    const [letters, setLetters] = useState("");
    const [selection, setSelection] = useState(null);
    const [verified, setVerified] = useState(false);
    const [busy, setBusy] = useState(false);
    const input = SDK.React.useRef(null);
    const format = value => value.slice(0, 4) + "-" + value.slice(4);
    const code = format(letters);
    const [label, setLabel] = useState("Arya voice client");
    const [status, setStatus] = useState("");
    const [credentials, setCredentials] = useState([]);

    const load = useCallback(() => SDK.fetchJSON(API + "/credentials")
      .then(data => setCredentials(data.credentials)).catch(error => setStatus(error.message)), []);
    useEffect(() => { load(); }, [load]);

    const check = async value => {
      setBusy(true);
      setStatus("Checking code…");
      try {
        await SDK.fetchJSON(API + "/check", json("POST", { user_code: value }));
        setVerified(true);
        setStatus("");
      } catch (error) {
        setStatus(error.message);
      } finally {
        setBusy(false);
      }
    };

    const trackSelection = event => setSelection([event.target.selectionStart, event.target.selectionEnd]);
    const cells = Array.from({ length: 8 }, (_, index) => {
      const active = selection && index >= Math.min(selection[0], 7) && index <= Math.max(selection[0], selection[1] - 1);
      return h("span", { key: index, "aria-hidden": true, onPointerDown: event => {
        if (busy) return;
        event.preventDefault();
        input.current.focus();
        input.current.setSelectionRange(index, index + 1);
      }, style: { display: "grid", placeItems: "center", border: "1px solid", borderRadius: ".4rem",
        borderColor: active ? "currentColor" : "var(--border, currentColor)",
        outline: active ? "2px solid currentColor" : undefined, outlineOffset: "-2px",
        height: "clamp(2.6rem, 8vw, 3.4rem)", minWidth: 0, font: "600 1.45rem monospace",
        cursor: "text" } }, letters[index] || "");
    });

    const decide = approved => {
      setBusy(true);
      return SDK.fetchJSON(API + "/decide", json("POST", { user_code: code, label, approved }))
      .then(() => {
        setStatus(approved ? "Approved. Return to your voice client." : "Request denied.");
        setLetters("");
        setVerified(false);
        // The client collects its credential on its next poll, a few seconds from now.
        if (approved) setTimeout(load, 8000);
      }).catch(error => setStatus(error.message)).finally(() => setBusy(false));
    };
    const revoke = id => SDK.fetchJSON(API + "/credentials/" + encodeURIComponent(id), json("DELETE"))
      .then(() => { setStatus("Revoked."); return load(); })
      .catch(error => setStatus(error.message));
    const when = seconds => new Date(seconds * 1000).toLocaleString();

    return h("div", { className: "flex flex-col gap-4", style: { width: "100%", maxWidth: "30rem", margin: "2rem auto" } },
      h(Card, null,
        h(CardHeader, null, h(CardTitle, null, verified ? "Authorize Arya" : "Link a voice client")),
        h(CardContent, { className: "flex flex-col gap-3" },
          verified ? h(SDK.React.Fragment, null,
            h("p", null, "Approve ", h("strong", null, code), " only if you started this request. " +
              "This client can use voice commands and tools under any device name on your profile."),
            h(Label, { htmlFor: "voice-label" }, "Label"),
            h(Input, { id: "voice-label", value: label, disabled: busy, maxLength: 100,
              onChange: event => setLabel(event.target.value) }),
            h("div", { className: "flex gap-2" },
              h(Button, { disabled: busy || !label.trim(), onClick: () => decide(true) }, "Approve"),
              h(Button, { variant: "outline", disabled: busy, onClick: () => decide(false) }, "Deny"),
              h(Button, { variant: "ghost", disabled: busy, onClick: () => {
                setVerified(false); setLetters(""); setStatus("");
              } }, "Change code")))
            : h("form", { className: "flex flex-col gap-3", onSubmit: event => {
                event.preventDefault();
                if (!busy && letters.length === 8) check(code);
              } },
              h(Label, { htmlFor: "voice-code" }, "Enter or paste the code from your voice client"),
              h("div", { style: { position: "relative", display: "grid", alignItems: "center", gap: ".22rem",
                gridTemplateColumns: "repeat(4,minmax(0,1fr)) auto repeat(4,minmax(0,1fr))" } },
                h("input", { id: "voice-code", ref: input, value: letters, disabled: busy, autoFocus: true,
                  autoComplete: "one-time-code", autoCapitalize: "characters", spellCheck: false,
                  style: { position: "absolute", inset: 0, width: "100%", opacity: 0, pointerEvents: "none" },
                  onFocus: trackSelection, onSelect: trackSelection, onBlur: () => setSelection(null),
                  onChange: event => {
                    setLetters(event.target.value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 8));
                    setStatus("");
                  },
                  onPaste: event => {
                    const text = event.clipboardData.getData("text").trim();
                    if (!/^[A-Z]{4}[-\s]?[A-Z]{4}$/i.test(text)) return;
                    event.preventDefault();
                    const value = text.toUpperCase().replace(/[-\s]/g, "");
                    setLetters(value);
                    check(format(value));
                  } }),
                ...cells.slice(0, 4), h("span", { "aria-hidden": true }, "–"), ...cells.slice(4)),
              h(Button, { type: "submit", disabled: busy || letters.length !== 8 }, "Continue")),
          h("p", { className: "text-sm", role: "status", "aria-live": "polite" }, status))),
      h("details", null,
        h("summary", { style: { cursor: "pointer" } }, "Linked clients"),
        h(CardContent, { className: "flex flex-col gap-2" },
          credentials.length ? credentials.map(credential =>
            h("div", { key: credential.id, className: "flex items-center justify-between gap-2 text-sm" },
              h("span", null, `${credential.label}, linked ${when(credential.created_at)}, last used ${when(credential.last_used_at)}`),
              h(Button, { variant: "outline", onClick: () => revoke(credential.id) }, "Revoke")))
            : h("p", { className: "text-sm text-muted-foreground" }, "No linked clients."))));
  }

  window.__HERMES_PLUGINS__.register("hermes-converse", VoiceDevices);
})();
