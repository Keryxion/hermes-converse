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
    const [code, setCode] = useState("");
    const [label, setLabel] = useState("Arya voice client");
    const [status, setStatus] = useState("");
    const [credentials, setCredentials] = useState([]);

    const load = useCallback(() => SDK.fetchJSON(API + "/credentials")
      .then(data => setCredentials(data.credentials)).catch(error => setStatus(error.message)), []);
    useEffect(() => { load(); }, [load]);

    const decide = approved => SDK.fetchJSON(API + "/decide", json("POST", { user_code: code, label, approved }))
      .then(() => {
        setStatus(approved ? "Approved. Return to your voice client." : "Request denied.");
        setCode("");
        // The client collects its credential on its next poll, a few seconds from now.
        if (approved) setTimeout(load, 8000);
      }).catch(error => setStatus(error.message));
    const revoke = id => SDK.fetchJSON(API + "/credentials/" + encodeURIComponent(id), json("DELETE"))
      .then(() => { setStatus("Revoked. Its voice connections close within seconds."); return load(); })
      .catch(error => setStatus(error.message));
    const when = seconds => new Date(seconds * 1000).toLocaleString();

    return h("div", { className: "flex flex-col gap-4" },
      h(Card, null,
        h(CardHeader, null, h(CardTitle, null, "Link a voice client")),
        h(CardContent, { className: "flex flex-col gap-3" },
          h("p", { className: "text-sm text-muted-foreground" },
            "Enter the code shown or spoken by the client you are setting up. Approve only a request you " +
            "started: it grants voice access to this profile, including its commands and tools, under any device name."),
          h(Label, { htmlFor: "voice-code" }, "Code"),
          h(Input, { id: "voice-code", value: code, maxLength: 16, autoComplete: "off", spellCheck: false,
            onChange: event => setCode(event.target.value) }),
          h(Label, { htmlFor: "voice-label" }, "Label"),
          h(Input, { id: "voice-label", value: label, maxLength: 100, onChange: event => setLabel(event.target.value) }),
          h("div", { className: "flex gap-2" },
            h(Button, { disabled: !code.trim(), onClick: () => decide(true) }, "Approve"),
            h(Button, { variant: "outline", disabled: !code.trim(), onClick: () => decide(false) }, "Deny")),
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
