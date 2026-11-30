(function () {
  "use strict";
  const SDK = window.__HERMES_PLUGIN_SDK__;
  const h = SDK.React.createElement;
  const { useState, useEffect, useCallback } = SDK.hooks;
  const { Card, CardHeader, CardTitle, CardContent, Button, Input, Label } = SDK.components;
  const API = "/api/plugins/hermes-converse";
  const json = (method, body) => ({ method, headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });

  function VoiceDevices() {
    const [groups, setGroups] = useState(["", ""]);
    const [verified, setVerified] = useState(false);
    const [busy, setBusy] = useState(false);
    const second = SDK.React.useRef(null);
    const code = groups.join("-");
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

    const codeField = index => h(Input, {
      id: index ? "voice-code-second" : "voice-code", ref: index ? second : undefined,
      value: groups[index], maxLength: 4, disabled: busy, spellCheck: false,
      autoComplete: "off", autoCapitalize: "characters",
      "aria-label": index ? "Last four code letters" : "First four code letters",
      placeholder: "••••", style: { width: "6em", textAlign: "center", fontFamily: "monospace",
        letterSpacing: ".18em", fontSize: "1.25rem" },
      onChange: event => {
        const value = event.target.value.toUpperCase().replace(/[^A-Z]/g, "");
        setGroups(index ? [groups[0], value] : [value, groups[1]]);
        setStatus("");
        if (!index && value.length === 4) second.current?.focus();
      },
      onPaste: event => {
        const match = event.clipboardData.getData("text").trim().match(/^([a-z]{4})[-\s]?([a-z]{4})$/i);
        if (!match) return;
        event.preventDefault();
        const parts = match.slice(1).map(part => part.toUpperCase());
        setGroups(parts);
        check(parts.join("-"));
      }
    });

    const decide = approved => {
      setBusy(true);
      return SDK.fetchJSON(API + "/decide", json("POST", { user_code: code, label, approved }))
      .then(() => {
        setStatus(approved ? "Approved. Return to your voice client." : "Request denied.");
        setGroups(["", ""]);
        setVerified(false);
        // The client collects its credential on its next poll, a few seconds from now.
        if (approved) setTimeout(load, 8000);
      }).catch(error => setStatus(error.message)).finally(() => setBusy(false));
    };
    const revoke = id => SDK.fetchJSON(API + "/credentials/" + encodeURIComponent(id), json("DELETE"))
      .then(() => { setStatus("Revoked."); return load(); })
      .catch(error => setStatus(error.message));
    const when = seconds => new Date(seconds * 1000).toLocaleString();

    return h("div", { className: "flex flex-col gap-4" },
      h(Card, null,
        h(CardHeader, null, h(CardTitle, null, "Link a voice client")),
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
                setVerified(false); setGroups(["", ""]); setStatus("");
              } }, "Change code")))
            : h("form", { className: "flex flex-col gap-3", onSubmit: event => {
                event.preventDefault();
                if (!busy && groups.every(part => part.length === 4)) check(code);
              } },
              h(Label, { htmlFor: "voice-code" }, "Enter or paste the code from your voice client"),
              h("div", { className: "flex items-center gap-2" },
                codeField(0), h("span", { "aria-hidden": true }, "–"), codeField(1)),
              h(Button, { type: "submit", disabled: busy || groups.some(part => part.length !== 4),
                className: "self-start" }, "Continue")),
          h("p", { className: "text-sm", role: "status", "aria-live": "polite" }, status))),
      h(Card, null,
        h(CardHeader, null, h(CardTitle, null, "Linked clients")),
        h(CardContent, { className: "flex flex-col gap-2" },
          credentials.length ? credentials.map(credential =>
            h("div", { key: credential.id, className: "flex items-center justify-between gap-2 text-sm" },
              h("span", null, `${credential.label}, linked ${when(credential.created_at)}, last used ${when(credential.last_used_at)}`),
              h(Button, { variant: "outline", onClick: () => revoke(credential.id) }, "Revoke")))
            : h("p", { className: "text-sm text-muted-foreground" }, "No linked clients."))));
  }

  window.__HERMES_PLUGINS__.register("hermes-converse", VoiceDevices);
})();
