"use strict";

const state = { role: "", config: null, status: null, devices: null, receivers: [], bluetooth: { devices: [], controllers: [] } };
const $ = (id) => document.getElementById(id);
const views = ["overview", "audio", "bluetooth", "network", "system", "help"];

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers, credentials: "omit", cache: "no-store" });
  let body = {};
  try { body = await response.json(); } catch (_) { body = {}; }
  if (!response.ok) throw new Error(body.error || `Request failed (${response.status})`);
  return body;
}

function showToast(message, isError = false) {
  const toast = $("toast");
  toast.textContent = message;
  toast.classList.toggle("toast-error", isError);
  toast.hidden = false;
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => { toast.hidden = true; }, 4200);
}

function setView(name) {
  for (const view of views) {
    const active = view === name;
    $(`view-${view}`).hidden = !active;
    $(`view-${view}`).classList.toggle("active", active);
  }
  document.querySelectorAll("[data-view]").forEach((button) => {
    const active = button.dataset.view === name;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  const titles = { overview: "Overview", audio: "Audio", bluetooth: "Bluetooth", network: "Network", system: "System", help: "Help" };
  $("page-title").textContent = titles[name] || "Overview";
  if (name !== "network") {
    $("wifi-login").value = "";
    $("wifi-password").value = "";
  }
  if (name === "audio") {
    refreshLevel();
    refreshAudioDevices();
  }
  if (name === "bluetooth") refreshBluetooth();
}

function nodeIdentity(status) {
  const hostname = String(status.hostname || "").toLowerCase();
  const role = status.role || "node";
  if (role === "sender") {
    const match = hostname.match(/^pamr-sender-([a-z])$/);
    const group = match ? match[1].toUpperCase() : null;
    return {
      heading: group ? `Sender ${group}` : "Sender",
      details: group ? `Group ${group}` : "—",
      sidebar: group ? `Sender · Group ${group}` : "Sender",
      group,
    };
  }
  if (role === "receiver") {
    const grouped = hostname.match(/^pamr-receiver-([a-z])-([a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?)$/);
    if (grouped) {
      const group = grouped[1].toUpperCase();
      const receiverId = grouped[2];
      return {
        heading: `Receiver ${group} · ${receiverId}`,
        details: `Group ${group} · ID ${receiverId}`,
        sidebar: `Receiver · Group ${group} · ID ${receiverId}`,
        group,
      };
    }
    const legacy = hostname.match(/^pamr-receiver-([a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?)$/);
    const receiverId = legacy ? legacy[1] : null;
    return {
      heading: receiverId ? `Receiver · ${receiverId}` : "Receiver",
      details: receiverId ? `ID ${receiverId}` : "—",
      sidebar: receiverId ? `Receiver · ID ${receiverId}` : "Receiver",
      group: null,
    };
  }
  return { heading: "PAMR node", details: "—", sidebar: role, group: null };
}

function setInput(id, value) {
  const node = $(id);
  if (node) node.value = value == null ? "" : String(value);
}

function renderAudioDevices(devices, reset = false) {
  for (const key of ["capture", "playback"]) {
    const select = $(key + "-device");
    const hint = $(key + "-usb");
    const usb = devices.latest_usb?.[key];
    const selected = reset ? state.config.audio[key + "_device"] : select.value;
    if (reset || JSON.stringify(devices[key]) !== JSON.stringify(state.devices?.[key])) {
      populateDeviceSelect(select.id, devices[key], selected);
    }
    if (!usb) {
      hint.textContent = devices.latest_usb == null ? "USB detection unavailable."
        : "No USB " + key + " device detected.";
      continue;
    }
    const title = document.createElement("strong");
    title.textContent = "Last USB " + key + " device detected · " + usb.model;
    const match = document.createElement("code");
    match.textContent = usb.endpoints.join(" · ");
    hint.replaceChildren(title, match);
  }
  state.devices = devices;
  if (state.role === "receiver") renderReceiverTiming();
}

let readingDevices = false;
async function refreshAudioDevices() {
  if (!state.config || readingDevices || document.hidden) return;
  readingDevices = true;
  try {
    const devices = await api("/api/devices");
    if (!$("view-audio").contains(document.activeElement) || document.activeElement.tagName !== "SELECT") {
      if (JSON.stringify(devices) !== JSON.stringify(state.devices)) renderAudioDevices(devices);
    }
  } catch (_) {
    for (const key of ["capture", "playback"]) $(key + "-usb").textContent = "USB detection unavailable.";
    state.devices = null;
  } finally {
    readingDevices = false;
  }
}

function populateDeviceSelect(id, items, selected) {
  const select = $(id);
  const values = Array.isArray(items) ? [...items] : [];
  if (!values.includes(selected)) values.unshift(selected);
  select.replaceChildren();
  for (const value of values) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value || "Please Select";
    select.append(option);
  }
  select.value = selected;
}

function populateNetworkAdapters(adapters, selected) {
  const select = $("audio-interface");
  select.replaceChildren(new Option(state.role === "sender" ? "Automatic (system route)" : "Automatic (all interfaces)", ""));
  for (const adapter of adapters || []) {
    select.add(new Option(`${adapter.name} · ${adapter.kind} · ${adapter.address}`, adapter.name));
  }
  if (selected && !(adapters || []).some((adapter) => adapter.name === selected)) {
    select.add(new Option(`${selected} · unavailable`, selected));
  }
  select.value = selected || "";
}

function populateDiscoveryAdapters(adapters, selected) {
  const select = $("discovery-interface");
  select.replaceChildren();
  for (const adapter of adapters || []) {
    select.add(new Option(`${adapter.name} · ${adapter.kind} · ${adapter.address}`, adapter.name));
  }
  if (selected && !(adapters || []).some((adapter) => adapter.name === selected)) {
    select.add(new Option(`${selected} · unavailable`, selected));
  }
  if (!select.options.length) select.add(new Option("No connected adapters", ""));
  select.value = selected || select.options[0].value;
}

// PCM and Opus share the PAMR v1 header within the IPv4 UDP payload.
const packetHeader = 28;
const udpLimit = 1472;
const timingSliders = document.querySelectorAll(".timing-field input");
const ms = (value) => `${Number(Number(value).toFixed(4))} ms`;

// Keep the requested buffers separate so dragging a minimum up and back
// doesn't leave a large buffer behind.
let requestedTiming = {};
let effectiveTiming = {};

const kbps = (bps) => `${(bps / 1000).toLocaleString()} kbps`;
const pcmRate = (audio) => audio.rate * audio.channels * 16;
const codecName = (value) => value === "opus" ? "Opus" : "PCM";

function renderCodec() {
  const audio = state.config.audio;
  const receiver = state.role === "receiver";
  const sender = state.status?.network?.sender;
  const codec = $("network-codec");
  const opus = !receiver && codec.value === "opus";
  const slider = $("opus-kbps");
  codec.disabled = codec.hidden = receiver;
  $("detected-codec").hidden = !receiver;
  $("opus-scale").hidden = slider.disabled = slider.hidden = !opus;
  $("opus-period-field").hidden = $("opus-period").disabled = !opus;
  $("packet-field").hidden = receiver || opus;
  if (receiver) {
    const detected = sender?.online && sender.codec;
    $("detected-codec").textContent = detected ? `Auto · ${codecName(sender.codec)}` : "Waiting for sender";
    $("network-bitrate").value = detected ? kbps(sender.bitrate_bps) : "—";
    $("codec-help").textContent = state.opusAvailable ? "This receiver follows PCM and Opus automatically." : "Only PCM is available. Install libopus0 for Opus.";
    $("bitrate-help").textContent = "The sender sets the bitrate for the group.";
  } else {
    $("network-bitrate").value = opus ? kbps(slider.valueAsNumber * 1000) : kbps(pcmRate(audio));
    slider.setAttribute("aria-valuetext", `${slider.value} kbps`);
    $("codec-help").textContent = opus ? "Update every receiver before switching to Opus. Older receivers only play PCM."
      : codec.options[1].disabled ? "Opus requires libopus0 and 48 kHz mono or stereo."
      : "PCM preserves every sample. Opus saves network bandwidth.";
    $("bitrate-help").textContent = opus ? "Higher bitrates preserve more detail. Rates exclude packet headers."
      : "PCM bitrate follows the local audio format. Select Opus to adjust it.";
  }
}

for (const id of ["network-codec", "opus-kbps", "opus-period"]) {
  $(id).addEventListener("input", () => {
    renderTiming();
    $("audio-save-state").textContent = "Unsaved audio settings";
  });
}
$("opus-reset").addEventListener("click", () => {
  $("opus-kbps").value = $("opus-kbps").defaultValue;
  $("opus-kbps").dispatchEvent(new Event("input"));
});

function loadTiming({ audio, receiver }) {
  const packet = $("packet-ms");
  const receiverMode = state.role === "receiver";
  $("detected-timing").hidden = !receiverMode;
  $("network-codec").options[1].disabled = !state.opusAvailable || audio.rate !== 48000 || audio.channels > 2;
  $("network-codec").value = audio.codec || "pcm";
  $("opus-kbps").max = audio.channels === 1 ? "256" : "320";
  $("opus-kbps").value = audio.opus_kbps ?? 160;
  $("opus-limit").textContent = `${$("opus-kbps").max} kbps`;
  $("opus-period").value = [2.5, 5, 10, 20].includes(audio.packet_ms) ? audio.packet_ms : 5;
  $("jitter-field").hidden = !receiverMode;
  $("max-buffer-field").hidden = !receiverMode;
  const framesPerMs = audio.rate / 1000;
  packet.min = Math.ceil(0.5 * framesPerMs) * 1000 / audio.rate;
  packet.max = Math.floor(30 * audio.rate / 1000) * 1000 / audio.rate;
  // Quarter milliseconds give convenient whole frames at 48 kHz. Preserve
  // custom whole-frame periods and snap other rates in frames on input.
  packet.step = audio.rate % 4000 === 0 && Number.isInteger(audio.packet_ms * 4) ? "0.25" : "any";
  requestedTiming = {
    "packet-ms": audio.packet_ms,
    "jitter-ms": audio.jitter_ms,
    "alsa-buffer-ms": audio.alsa_buffer_ms,
    "max-buffer-ms": receiver.max_buffer_ms,
  };
  renderTiming();
}

function detectedPeriod() {
  const sender = state.status?.network?.sender;
  return sender?.online ? sender.packet_ms : null;
}

function renderReceiverTiming() {
  const minimum = state.devices?.playback_buffer_min_ms?.[$("playback-device").value] || 0;
  $("alsa-buffer-help").textContent = minimum
    ? `This output uses at least ${ms(minimum)}. Your saved buffer preference still applies to other devices.`
    : "Local hardware buffer. PAMR requests at least two packets.";
  const period = detectedPeriod();
  const sender = state.status?.network?.sender;
  $("detected-period").value = period ? ms(period) : "—";
  $("detected-source").textContent = period ? `Auto · Sender ${sender.address}`
    : sender?.online ? "Detecting packet period…" : "Waiting for sender";
  const notice = $("stream-buffers");
  notice.hidden = !period;
  if (!period) return;
  // Mirror BridgeConfig's packet counts without changing slider preferences.
  const prefill = Math.max(1, Math.ceil(effectiveTiming["jitter-ms"] / period));
  const alsa = Math.max(2, Math.ceil(Math.max(minimum, effectiveTiming["alsa-buffer-ms"]) / period));
  const limit = Math.max(prefill + 2, Math.ceil(effectiveTiming["max-buffer-ms"] / period));
  notice.textContent = `At ${ms(period)} per packet · Prefill ${ms(prefill * period)} · ALSA request ${ms(alsa * period)} · Maximum ${ms(limit * period)}. Buffers round up to whole packets.`;
}

$("playback-device").addEventListener("change", renderReceiverTiming);

function renderTiming() {
  renderCodec();
  const { rate, channels } = state.config.audio;
  const opus = !$("opus-period").disabled;
  const period = opus ? Number($("opus-period").value) : requestedTiming["packet-ms"];
  effectiveTiming = { "packet-ms": period };
  $("packet-ms").value = period;
  const payload = opus ? $("opus-kbps").valueAsNumber * period / 8 : Math.round(rate * period / 1000) * channels * 2;
  const datagrams = Math.ceil(payload / (udpLimit - packetHeader));
  $(opus ? "opus-size" : "packet-size").textContent = datagrams > 1
    ? `${datagrams} UDP datagrams per period. Update all receivers before using split PCM.`
    : `${payload + packetHeader} of ${udpLimit} UDP bytes.`;
  const notes = [];
  function buffer(id, minimum) {
    const input = $(id);
    const value = Math.max(minimum, requestedTiming[id]);
    effectiveTiming[id] = value;
    // Preserve valid fractional settings from existing configurations.
    input.step = Number.isInteger(minimum * 10) && Number.isInteger(value * 10) ? "0.1" : "any";
    input.min = minimum;
    input.value = value;
    if (value > requestedTiming[id]) notes.push(`${input.labels[0].textContent} raised to ${ms(value)}.`);
    return value;
  }
  if (state.role === "receiver") {
    const jitter = buffer("jitter-ms", 0.5);
    buffer("alsa-buffer-ms", 1);
    buffer("max-buffer-ms", jitter + 1);
  } else {
    buffer("alsa-buffer-ms", 2 * period);
  }

  for (const input of timingSliders) {
    const field = input.closest(".timing-field");
    input.disabled = field.hidden;
    if (field.hidden) continue;
    const scale = field.querySelector(".timing-scale");
    const reset = scale.querySelector("button");
    const value = ms(input.value);
    field.querySelector("output").value = value;
    input.setAttribute("aria-valuetext", value);
    scale.firstElementChild.textContent = ms(input.min);
    scale.lastElementChild.textContent = ms(input.max);
    const target = Number(input.defaultValue);
    reset.disabled = target < Number(input.min) || target > Number(input.max)
      || (input.id === "packet-ms" && !Number.isInteger(rate * target / 1000));
    reset.setAttribute("aria-label", `Reset ${input.labels[0].textContent} to ${ms(target)}`);
    reset.title = reset.disabled ? "The default is outside the current valid range." : "";
  }
  $("timing-notice").textContent = notes.join(" ");
  $("timing-notice").hidden = !notes.length;
  if (state.role === "receiver") renderReceiverTiming();
}

for (const input of timingSliders) {
  input.addEventListener("input", () => {
    if (input.id === "packet-ms") {
      const rate = state.config.audio.rate;
      requestedTiming[input.id] = Math.round(input.valueAsNumber * rate / 1000) * 1000 / rate;
    } else {
      requestedTiming[input.id] = input.valueAsNumber === Number(input.min)
        ? Number(input.min) : Math.round(input.valueAsNumber * 10) / 10;
    }
    renderTiming();
    $("audio-save-state").textContent = "Unsaved audio settings";
  });
  input.closest(".timing-field").querySelector("button").addEventListener("click", () => {
    input.value = input.defaultValue;
    input.dispatchEvent(new Event("input"));
  });
}

function populateConfig(config) {
  state.config = config;
  const role = state.role;
  $("capture-field").hidden = role !== "sender";
  $("playback-field").hidden = role !== "receiver";
  $("discovery-panel").hidden = role !== "sender";
  $("allowlist-panel").hidden = role !== "receiver";
  $("targets-panel").hidden = role !== "sender";
  $("audio-interface-label").textContent = role === "sender" ? "Audio output adapter" : "Audio input adapter";
  $("audio-interface-help").textContent = role === "sender"
    ? "Choose Ethernet or Wi-Fi for outgoing audio. Switching also selects its discovery subnet."
    : "Choose which Ethernet or Wi-Fi adapter accepts audio packets. Automatic listens on all interfaces.";
  if (role === "sender") {
    $("discovery-panel").querySelector(".form-heading p").textContent = "Only receivers in this sender’s working group are discovered on the selected interface.";
  }
  $("capture-device").value = config.audio.capture_device;
  $("playback-device").value = config.audio.playback_device;
  loadTiming(config);
  loadDelays(config.receiver);
  $("audio-save-state").textContent = state.status?.service?.needs_device
    ? "Select a device and save to start audio." : "Saved settings are active.";
  setInput("volume-slider", config.audio.volume_percent);
  $("volume-slider").disabled = false;
  $("volume-value").textContent = `${config.audio.volume_percent}%`;
  $("volume-label").textContent = role === "sender" ? "Sender volume" : "Receiver volume";
  $("volume-description").textContent = role === "sender"
    ? "Changes the level sent to every receiver in this group."
    : "Changes playback level on this receiver only.";
  $("volume-help").textContent = role === "sender"
    ? "Receiver volume is separate. Boosting above 100% can distort loud audio."
    : "Sender volume is separate. Boosting above 100% can distort loud audio.";
  setInput("bind-address", config.network.bind);
  setInput("udp-port", config.network.port);
  setInput("socket-buffer", config.network.socket_buffer_bytes);
  populateNetworkAdapters(state.status?.network?.available_adapters, config.network.audio_interface || "");
  $("discovery-enabled").checked = Boolean(config.discovery.enabled);
  populateDiscoveryAdapters(state.status?.network?.available_adapters, config.discovery.interface);
  setInput("discovery-subnet", config.discovery.subnet);
  setInput("refresh-seconds", config.discovery.refresh_seconds);
  $("source-allowlist").value = config.receiver.source_allowlist.join("\n");
  $("static-targets").value = config.targets.map((target) => `${target.host}${target.port ? `:${target.port}` : ""}`).join("\n");
  setInput("stats-interval", config.runtime.stats_interval);
  $("audio-format").textContent = `${config.audio.rate.toLocaleString()} Hz · ${config.audio.channels} channel${config.audio.channels === 1 ? "" : "s"} · ${config.audio.format}`;
  updateSignalPath();
  updateTopology();
}

function updateSignalPath() {
  if (!state.config) return;
  const config = state.config;
  const sender = state.status?.network?.sender;
  const networkCodec = state.role === "sender" ? config.audio.codec : sender?.online && sender.codec;
  const bps = state.role === "sender" ? (networkCodec === "opus" ? config.audio.opus_kbps * 1000 : pcmRate(config.audio)) : sender?.bitrate_bps;
  $("wire-format").textContent = networkCodec ? `${codecName(networkCodec)} · ${kbps(bps)} · ${config.audio.rate / 1000} kHz` : "Auto · PCM / Opus";
  if (state.role === "receiver") renderCodec();
  const period = state.role === "sender" ? config.audio.packet_ms : detectedPeriod();
  $("packet-period").textContent = period ? `${ms(period)} packets` : "Waiting for sender";
  if (state.role === "receiver") renderReceiverTiming();
  if (state.role === "sender") {
    $("input-label").textContent = "CAPTURE SOURCE";
    $("input-device").textContent = config.audio.capture_device || "No device selected";
    $("input-detail").textContent = "ALSA input";
    $("output-label").textContent = "RECEIVER TARGETS";
    const count = state.receivers.length;
    const bluetooth = (state.bluetooth.devices || []).filter((device) => device.enabled).length;
    $("output-device").textContent = count || bluetooth ? `${count} network · ${bluetooth} Bluetooth` : "Listening for receivers";
    const route = state.status?.network?.audio_interfaces?.join(" + ") || "Route pending";
    $("output-detail").textContent = `${route} · UDP ${config.network.port} · unicast`;
  } else {
    $("input-label").textContent = "NETWORK INPUT";
    const route = state.status?.network?.listening_all ? "All interfaces"
      : state.status?.network?.audio_interfaces?.join(" + ") || "—";
    $("input-device").textContent = `${route} · UDP ${config.network.port}`;
    $("input-detail").textContent = `Listening at ${config.network.bind}`;
    $("output-label").textContent = "PLAYBACK DEVICE";
    $("output-device").textContent = config.audio.playback_device || "No device selected";
    $("output-detail").textContent = "ALSA output";
  }
}

function updateTopology() {
  if (!state.config || !state.status) return;
  const identity = nodeIdentity(state.status);
  const group = identity.group ? `Group ${identity.group}` : "Local group";
  const receiving = Boolean(state.status.network?.sender?.online);
  const expectedSender = identity.group ? `pamr-sender-${identity.group.toLowerCase()}` : "Audio sender";
  const senderName = state.role === "sender"
    ? state.status.hostname || "This sender"
    : receiving ? expectedSender : "No active sender";
  const senderNode = $("map-sender-name").closest(".topology-node");
  const senderOffline = state.role === "receiver" && !receiving;
  senderNode.classList.toggle("topology-empty", senderOffline);
  senderNode.parentElement.classList.toggle("sender-offline", senderOffline);
  $("map-sender-name").textContent = senderName;
  $("map-sender-detail").textContent = state.role === "sender"
    ? `${group} · this device`
    : receiving ? `${group} · receiving audio from ${state.status.network.sender.address}`
      : `${group} · waiting for audio packets`;

  const list = $("map-receivers");
  list.replaceChildren();
  const addReceiver = (name, detail, muted = false, bluetooth = false) => {
    const node = document.createElement("div");
    node.className = "topology-node topology-receiver";
    if (bluetooth) node.classList.add("topology-bluetooth");
    if (bluetooth) node.classList.add("topology-branch");
    if (muted) node.classList.add("topology-empty");
    const dot = document.createElement("span");
    dot.className = "topology-dot";
    dot.setAttribute("aria-hidden", "true");
    const copy = document.createElement("div");
    copy.className = "topology-copy";
    const role = document.createElement("span");
    role.className = "topology-role";
    role.textContent = bluetooth ? "BLUETOOTH RECEIVER" : "RECEIVER";
    const title = document.createElement("strong");
    title.textContent = name;
    const subtitle = document.createElement("small");
    subtitle.textContent = detail;
    copy.append(role, title, subtitle);
    node.append(dot, copy);
    list.append(node);
  };

  const addBluetoothReceivers = () => {
    for (const device of state.bluetooth.devices || []) {
      if (!device.enabled) continue;
      const controller = (state.bluetooth.controllers || []).find((item) => item.address === device.controller);
      addReceiver(device.name, `From this Pi · ${controller?.name || device.controller} · ${device.connected ? "connected" : "disconnected"}${device.error ? " · output needs attention" : ""}`, !device.connected, true);
    }
  };
  if (state.role === "receiver") {
    addReceiver(state.status.hostname || "This receiver", `This device · UDP ${state.config.network.port}`);
    addBluetoothReceivers();
    return;
  }

  addBluetoothReceivers();

  for (const receiver of state.receivers) {
    addReceiver(receiver.name || receiver.host, `${receiver.host} · UDP ${receiver.port}`);
  }
  const discovered = new Set(state.receivers.map((receiver) => `${receiver.host}:${receiver.port}`));
  for (const target of state.config.targets) {
    const port = target.port || state.config.network.port;
    if (!discovered.has(`${target.host}:${port}`)) {
      addReceiver(target.host, `Static target · UDP ${port} · presence not checked`, true);
    }
  }
  if (!list.childElementCount) addReceiver("No receivers discovered", `${group} · waiting for receiver announcements`, true);
}

function renderWifi(links) {
  if (links && !wifiAdapter.disabled && document.activeElement !== wifiAdapter) {
    const names = links.map(link => link.name);
    if (names.join() !== Array.from(wifiAdapter.options, o => o.value).slice(1).join()) {
      const selected = wifiAdapter.value;
      wifiAdapter.replaceChildren(new Option("Automatic", ""), ...names.map(name => new Option(name, name)));
      if (names.includes(selected)) wifiAdapter.value = selected;
    }
  }
  const panel = $("wifi-links");
  const overview = $("wifi-summary");
  panel.replaceChildren();
  overview.replaceChildren();
  overview.hidden = !links?.length;
  if (!links?.length) {
    panel.textContent = links ? "No Wi-Fi adapter detected." : "Wi-Fi information unavailable.";
    return;
  }
  for (const link of links) {
    const { name, ssid, mhz, channel, dbm } = link;
    const band = mhz >= 5925 && mhz <= 7125 ? "6 GHz"
      : mhz >= 4900 && mhz < 5925 ? "5 GHz"
      : mhz >= 2400 && mhz <= 2500 ? "2.4 GHz" : "";
    const radio = [band, channel && "Channel " + channel].filter(Boolean).join(" · ");
    const level = !Number.isFinite(dbm) ? 0 : dbm >= -55 ? 4 : dbm >= -65 ? 3 : dbm >= -75 ? 2 : 1;
    const quality = ["Signal unavailable", "Weak", "Fair", "Good", "Excellent"][level];
    const reading = link.state !== "Connected" ? link.state : level ? quality + " · " + dbm + " dBm" : quality;
    const row = document.createElement("div");
    row.className = "wifi-row";
    const bars = document.createElement("span");
    bars.className = "wifi-bars strength-" + level;
    bars.setAttribute("aria-hidden", "true");
    for (let i = 0; i < 4; i++) {
      const bar = document.createElement("i");
      if (i < level) bar.className = "filled";
      bars.append(bar);
    }
    const label = document.createElement("span");
    label.textContent = ["Wi-Fi", radio, reading].filter(Boolean).join(" · ");
    row.append(bars, label);
    overview.append(row.cloneNode(true));
    label.textContent = [name, ssid, radio, mhz && mhz + " MHz", reading].filter(Boolean).join(" · ");
    panel.append(row);
  }
}

function renderStatus(status) {
  state.status = status;
  renderWifi(status.network?.wifi);
  const service = status.service || {};
  const active = Boolean(service.active);
  const identity = nodeIdentity(status);
  $("sidebar-hostname").textContent = status.hostname || "PAMR node";
  $("sidebar-role").textContent = identity.sidebar;
  $("node-identity").textContent = identity.heading;
  $("footer-host").textContent = status.hostname || "LOCAL NODE";
  $("detail-hostname").textContent = status.hostname || "—";
  if (powerScheduled && !$("connection-dot").classList.contains("connected")) {
    powerScheduled = false;
    $("power-status").textContent = "The dashboard is back online. Confirm power actions with your Pi administrator login.";
  }
  $("device-restart").disabled = $("device-shutdown").disabled = !status.hostname || powerScheduled;
  if (initialPowerAction && status.hostname) {
    openPowerDialog(initialPowerAction);
    initialPowerAction = null;
  }
  $("detail-role").textContent = status.role || "—";
  $("detail-node-id").textContent = identity.details;
  $("detail-unit").textContent = service.unit || "—";
  $("detail-network").textContent = status.role === "sender"
    ? `${status.network?.interface || "—"} · ${status.network?.subnet || "—"}`
    : "Avahi announcement · local interfaces";
  $("detail-endpoint").textContent = `${status.network?.port || "—"} / UDP`;
  $("detail-restarts").textContent = String(service.restarts ?? 0);
  const route = status.network?.audio_interfaces || [];
  const routeText = active ? (route.length ? route.join(" + ")
    : status.role === "receiver" && status.network?.listening_all ? "All interfaces"
    : status.network?.audio_interface ? `${status.network.audio_interface} unavailable`
    : status.role === "sender" ? "Waiting for a receiver route" : "No active adapter") : "Audio service stopped";
  $("current-audio-interface").textContent = routeText;
  $("current-audio-route-detail").textContent = status.role === "sender"
    ? status.network?.audio_interface ? "Outgoing UDP is assigned to the selected adapter."
      : status.network?.route_target ? `System route to ${status.network.route_target}.`
      : "Connect a receiver to show its system route."
    : status.network?.audio_interface ? "Only packets received on this adapter are played."
      : status.network?.listening_all ? "UDP listens on every local IPv4 interface."
      : `UDP listens at ${state.config?.network?.bind || "the configured address"}.`;
  if (state.config && document.activeElement !== $("audio-interface")) {
    const selected = $("audio-interface").value;
    populateNetworkAdapters(status.network?.available_adapters, selected);
  }
  if (state.config && document.activeElement !== $("discovery-interface")) {
    const selected = $("discovery-interface").value;
    populateDiscoveryAdapters(status.network?.available_adapters, selected);
  }
  $("service-status").classList.toggle("is-running", active);
  $("service-status").classList.toggle("is-stopped", !active);
  $("service-status").querySelector("span").textContent = active ? "Service running" : "Service stopped";
  $("service-orb").classList.toggle("is-running", active);
  $("live-tag").classList.toggle("is-live", active);
  $("live-tag").lastChild.textContent = active ? " LIVE" : " STANDBY";
  $("service-summary").textContent = active
    ? `${service.substate || "active"} · ${service.enabled ? "starts on boot" : "not enabled at boot"}`
    : `${service.enabled ? "Enabled for boot" : "Disabled at boot"} · audio process is stopped`;
  if (status.role === "receiver") {
    $("endpoint-title").textContent = receiverServiceTitle(status);
  }
  if (service.needs_device) {
    $("service-summary").textContent = "Choose a device in Audio → Device routing and save to start audio.";
  }
  $("start-button").disabled = active || Boolean(service.needs_device);
  $("restart-button").disabled = Boolean(service.needs_device);
  $("stop-button").disabled = !active;
  $("connection-dot").classList.add("connected");
  $("connection-label").textContent = "Dashboard connected";
  renderMetrics(status.health || "", status.role || "");
  updateSignalPath();
  updateTopology();
}

function receiverServiceTitle(status) {
  if (!status.service?.active) return "Receiver stopped";
  return status.network?.sender?.online ? "Receiving audio" : "Waiting for sender";
}

function renderMetrics(line, role) {
  $("health-line").textContent = line || "No health line has been reported yet.";
  let values;
  if (role === "sender") {
    const match = line.match(/source=(\d+) packets.*fanout=(\d+) datagrams.*errors=(\d+), targets=(\d+)/);
    if (!match) return;
    values = [match[1], match[2], match[3]];
    $("metric-a-label").textContent = "captured";
    $("metric-b-label").textContent = `${match[4]} target(s)`;
    $("metric-c-label").textContent = "send errors";
  } else {
    const match = line.match(/rx=(\d+), accepted=(\d+), played=(\d+), silence=(\d+), late=(\d+), duplicate=(\d+), overflow=(\d+), drift-drops=(\d+), resyncs=(\d+), denied=(\d+), malformed=(\d+)/);
    if (!match) return;
    values = [match[1], match[2], match[7]];
    $("metric-a-label").textContent = "received";
    $("metric-b-label").textContent = "played";
    $("metric-c-label").textContent = "overflow";
  }
  ["metric-a", "metric-b", "metric-c"].forEach((id, index) => { $(id).textContent = Number(values[index]).toLocaleString(); });
}

function renderReceivers(result) {
  const list = $("receiver-list");
  list.replaceChildren();
  const identity = nodeIdentity(state.status || {});
  if (state.role !== "sender") {
    $("endpoint-eyebrow").textContent = "RECEIVER SERVICE";
    $("endpoint-title").textContent = receiverServiceTitle(state.status || {});
    $("receiver-count").textContent = "ON";
    const note = document.createElement("p");
    note.className = "receiver-row receiver-self";
    note.textContent = `${identity.group ? `Group ${identity.group} · ` : ""}UDP ${state.config?.network.port || 5004} · dashboard :8080`;
    list.append(note);
    $("receiver-footnote").textContent = identity.group
      ? `Only senders in Group ${identity.group} discover this receiver automatically.`
      : "This receiver is discoverable by senders on the configured network.";
    updateSignalPath();
    updateTopology();
    return;
  }
  state.receivers = Array.isArray(result.receivers) ? result.receivers : [];
  $("receiver-count").textContent = String(state.receivers.length).padStart(2, "0");
  if (!state.receivers.length) {
    const note = document.createElement("p");
    note.className = "empty-state";
    const discoveryInterface = state.config?.discovery?.interface;
    const interfaceUnavailable = state.config?.discovery?.enabled && discoveryInterface
      && !(state.status?.network?.available_adapters || []).some((adapter) => adapter.name === discoveryInterface);
    let message = identity.group
      ? `No receiver from Group ${identity.group} is visible on this interface.`
      : "No matching receiver is currently visible on this interface.";
    if (interfaceUnavailable) {
      message = `Discovery interface ${discoveryInterface} has no active IPv4 connection. Choose a connected adapter in Network.`;
    }
    note.textContent = result.error || message;
    list.append(note);
  } else {
    for (const receiver of state.receivers) {
      const row = document.createElement("div");
      row.className = "receiver-row";
      const copy = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = receiver.name || receiver.host;
      const meta = document.createElement("small");
      meta.textContent = `${receiver.host} · audio UDP ${receiver.port} · dashboard available`;
      copy.append(name, meta);
      const link = document.createElement("a");
      link.className = "receiver-link";
      link.href = receiver.url;
      link.target = "_blank";
      link.rel = "noreferrer";
      link.textContent = "Open ↗";
      link.setAttribute("aria-label", `Open dashboard for receiver ${receiver.name || receiver.host}`);
      row.append(copy, link);
      list.append(row);
    }
  }
  $("receiver-footnote").textContent = identity.group
    ? `Showing receivers in working Group ${identity.group}.`
    : "Each receiver has its own dashboard on the local network.";
  updateSignalPath();
  updateTopology();
}

async function refreshStatus() {
  const status = await api("/api/status");
  renderStatus(status);
}

async function refreshAll() {
  try {
    const [status, config, devices, receivers, logs] = await Promise.all([
      api("/api/status"), api("/api/config"), api("/api/devices"), api("/api/receivers"), api("/api/logs"),
    ]);
    state.role = status.role;
    state.opusAvailable = Boolean(config.opus_available);
    renderStatus(status);
    populateConfig(config.config);
    renderAudioDevices(devices, true);
    renderReceivers(receivers);
    renderLogs(logs.lines || []);
  } catch (error) {
    showToast(error.message || "Could not refresh dashboard.", true);
  }
}

function renderLogs(lines) {
  const output = $("log-output");
  output.textContent = lines.length ? lines.join("\n") : "No service activity has been logged yet.";
  output.scrollTop = output.scrollHeight;
}

function setPath(object, path, value) {
  const parts = path.split(".");
  let current = object;
  for (const part of parts.slice(0, -1)) current = current[part];
  current[parts.at(-1)] = value;
}

function numberValue(id) {
  const value = $(id).valueAsNumber;
  if (!Number.isFinite(value)) throw new Error(`Enter a valid number for ${$(id).labels[0].textContent}.`);
  return value;
}

function configFromForms(section) {
  const next = structuredClone(state.config);
  if (section === "audio") {
    next.audio.volume_percent = numberValue("volume-slider");
    if (state.role === "sender") {
      next.audio.capture_device = $("capture-device").value;
      next.audio.codec = $("network-codec").value;
      next.audio.opus_kbps = numberValue("opus-kbps");
      next.audio.packet_ms = effectiveTiming["packet-ms"];
    } else {
      next.audio.playback_device = $("playback-device").value;
      next.audio.jitter_ms = effectiveTiming["jitter-ms"];
      next.receiver.max_buffer_ms = effectiveTiming["max-buffer-ms"];
    }
    next.audio.alsa_buffer_ms = effectiveTiming["alsa-buffer-ms"];
  }
  if (section === "network") {
    next.network.bind = $("bind-address").value.trim();
    next.network.port = numberValue("udp-port");
    next.network.socket_buffer_bytes = numberValue("socket-buffer");
    next.network.audio_interface = $("audio-interface").value;
    next.discovery.enabled = $("discovery-enabled").checked;
    next.discovery.interface = $("discovery-interface").value.trim();
    next.discovery.subnet = $("discovery-subnet").value.trim();
    next.discovery.refresh_seconds = numberValue("refresh-seconds");
    if (state.role === "receiver") {
      next.receiver.source_allowlist = $("source-allowlist").value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
    }
    if (state.role === "sender") {
      next.targets = $("static-targets").value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean).map((item) => {
        const match = item.match(/^([^:]+)(?::(\d+))?$/);
        if (!match) throw new Error(`Invalid target: ${item}`);
        const target = { host: match[1].trim() };
        if (match[2]) target.port = Number(match[2]);
        return target;
      });
    }
  }
  if (section === "system") next.runtime.stats_interval = numberValue("stats-interval");
  return next;
}

async function saveSection(section, stateId) {
  const stateNode = stateId ? $(stateId) : null;
  if (stateNode) stateNode.textContent = "Validating…";
  try {
    const config = configFromForms(section);
    const result = await api("/api/config", {
      method: "POST",
      body: JSON.stringify(config),
    });
    state.config = result.config;
    if (section === "audio") {
      loadTiming(result.config);
      if (result.started && state.devices) renderAudioDevices(state.devices, true);
    }
    if (stateNode) stateNode.textContent = result.started ? "Saved · service started"
      : result.restarted ? "Saved · service restarted" : "Saved";
    showToast(result.changed ? "Settings saved and applied." : "No settings changed.");
    await refreshStatus();
    if (section === "network") await refreshReceivers();
    updateSignalPath();
    updateTopology();
  } catch (error) {
    if (stateNode) stateNode.textContent = "Not saved";
    showToast(error.message || "Settings were not saved.", true);
  }
}

function delayControl(label, initial, onChange, help, disabled = false, accessibleLabel = label) {
  const field = btElement("div", "field timing-field delay-control");
  const heading = btElement("div", "volume-heading");
  const output = btElement("output", "");
  const slider = document.createElement("input");
  slider.type = "range";
  slider.min = "0";
  slider.max = "500";
  slider.step = "1";
  slider.disabled = disabled;
  slider.setAttribute("aria-label", accessibleLabel);
  heading.append(btElement("span", "", label), output);
  const scale = btElement("div", "timing-scale");
  const buttons = btElement("div", "delay-buttons");
  function display(value) {
    slider.value = value;
    output.value = ms(slider.value);
    slider.setAttribute("aria-valuetext", output.value);
  }
  for (const [text, delta] of [["−1 ms", -1], ["Reset", 0], ["+1 ms", 1]]) {
    const button = btButton(text, () => {
      const previous = slider.valueAsNumber;
      display(delta ? previous + delta : 0);
      if (previous !== slider.valueAsNumber) onChange(slider.valueAsNumber);
    }, disabled);
    button.setAttribute("aria-label", `${text} · ${accessibleLabel}`);
    buttons.append(button);
  }
  scale.append(btElement("span", "", "0 ms"), buttons, btElement("span", "", "500 ms"));
  slider.addEventListener("input", () => display(slider.value));
  slider.addEventListener("change", () => onChange(slider.valueAsNumber));
  field.append(heading, slider, scale, btElement("small", "delay-help", help));
  display(initial);
  return { field, display };
}

const receiverDelays = {};
function loadDelays(receiver) {
  $("delay-panel").hidden = state.role !== "receiver";
  if (state.role !== "receiver") return;
  for (const [key, label, help] of [
    ["delay_ms", "Receiver delay", "Applies to wired and Bluetooth outputs on this Pi."],
    ["wired_delay_ms", "Wired delay (non-Bluetooth outputs)", "Extra delay for the playback device only."],
  ]) {
    if (!receiverDelays[key]) {
      receiverDelays[key] = delayControl(label, receiver[key] ?? 0,
        (value) => saveLiveAudio(key, value), help);
      $("delay-controls").append(receiverDelays[key].field);
    }
    receiverDelays[key].display(receiver[key] ?? 0);
  }
}

// Serialize slider saves so a quick sequence of nudges cannot overwrite
// another control with an earlier copy of the configuration.
const pendingAudio = new Map();
let audioSaving = false;
async function saveLiveAudio(key, value) {
  if (!state.config) return;
  pendingAudio.set(key, value);
  if (audioSaving) return;
  audioSaving = true;
  const save = $("audio-form").querySelector('button[type="submit"]');
  save.disabled = true;
  try {
    while (pendingAudio.size) {
      const changes = new Map(pendingAudio);
      pendingAudio.clear();
      const next = structuredClone(state.config);
      for (const [name, setting] of changes) {
        const section = name === "volume_percent" ? next.audio : next.receiver;
        section[name] = setting;
      }
      try {
        const result = await api("/api/config", { method: "POST", body: JSON.stringify(next) });
        state.config = result.config;
      } catch (error) {
        for (const name of changes.keys()) {
          if (pendingAudio.has(name)) continue;
          if (name === "volume_percent") {
            $("volume-slider").value = state.config.audio.volume_percent;
            $("volume-value").textContent = `${state.config.audio.volume_percent}%`;
          } else {
            receiverDelays[name].display(state.config.receiver[name] ?? 0);
          }
        }
        showToast(error.message || "Could not save audio adjustment.", true);
      }
    }
  } finally {
    audioSaving = false;
    save.disabled = false;
  }
}

function renderLevel(result) {
  const available = result.available === true;
  const peaks = available ? result.peaks : [0, 0];
  ["level-left", "level-right"].forEach((id, index) => {
    const peak = Math.max(0, Math.min(1, Number(peaks[index]) || 0));
    const db = peak > 0 ? 20 * Math.log10(peak) : -48;
    $(id).style.setProperty("--level", `${Math.max(0, Math.min(100, (db + 48) / 48 * 100))}%`);
  });
  const indicator = $("clip-indicator");
  indicator.classList.toggle("is-clipping", available && result.clipping === true);
  indicator.textContent = !available ? "—" : result.clipping ? "CLIP" : "OK";
  const highest = Math.max(...peaks);
  $("level-caption").textContent = available
    ? `Peak ${highest > 0 ? `${Math.max(-48, 20 * Math.log10(highest)).toFixed(1)} dBFS` : "below −48 dBFS"}`
    : "Waiting for audio level…";
}

async function refreshLevel() {
  try { renderLevel(await api("/api/level")); }
  catch (_) { renderLevel({ available: false }); }
}

async function refreshReceivers() {
  try { renderReceivers(await api("/api/receivers")); }
  catch (error) { showToast(error.message || "Receiver scan failed.", true); }
}

async function refreshLogs() {
  try { renderLogs((await api("/api/logs")).lines || []); }
  catch (error) { showToast(error.message || "Could not read service logs.", true); }
}

async function serviceAction(action) {
  if ((action === "stop" || action === "restart") && !window.confirm(`${action[0].toUpperCase()}${action.slice(1)} the local audio service? Audio will pause briefly.`)) return;
  try {
    await api("/api/service", { method: "POST", body: JSON.stringify({ action }) });
    showToast(`Audio service ${action} request completed.`);
    await refreshStatus();
  } catch (error) {
    showToast(error.message || `Could not ${action} service.`, true);
  }
}

const powerDialog = $("power-dialog");
const powerForm = $("power-form");
let powerTarget = null;
let powerScheduled = false;
// A link can open the confirmation, but only submitting the form can schedule power.
let initialPowerAction = ["restart", "shutdown"].find(action => location.hash === "#system-" + action);
if (initialPowerAction || location.hash === "#system") {
  setView("system");
  if (initialPowerAction) history.replaceState(null, "", "#system");
}

function openPowerDialog(action) {
  const status = state.status;
  if (!status?.hostname || powerScheduled || powerDialog.open) return;
  powerTarget = { action, confirmHostname: status.hostname };
  const shutdown = action === "shutdown";
  const verb = shutdown ? "Shut down" : "Restart";
  const impact = status.role === "sender" ? "All receivers will lose audio from this sender." : "Audio on this Pi will stop.";
  const next = shutdown ? "You’ll need to turn the Pi back on in person." : "The dashboard will be offline until the Pi restarts.";
  $("power-title").textContent = verb + " " + nodeIdentity(status).heading + "?";
  $("power-description").textContent = status.hostname + " · " + impact + " " + next;
  $("power-confirm").textContent = verb + " Pi";
  $("power-confirm").className = "button " + (shutdown ? "button-danger-quiet" : "button-primary");
  $("power-error").textContent = "";
  powerDialog.showModal();
}

$("device-restart").onclick = () => openPowerDialog("restart");
$("device-shutdown").onclick = () => openPowerDialog("shutdown");
$("power-cancel").onclick = () => powerDialog.close();
powerDialog.oncancel = (event) => {
  if ($("power-confirm").disabled) event.preventDefault();
};
powerDialog.onclose = () => {
  powerForm.reset();
  powerTarget = null;
};
powerForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!powerTarget || powerScheduled || $("power-confirm").disabled) return;
  const body = { ...powerTarget, username: $("power-user").value.trim(), loginPassword: $("power-password").value };
  $("power-password").value = "";
  $("power-error").textContent = "";
  const controls = Array.from(powerForm.elements);
  controls.forEach(el => { el.disabled = true; });
  const label = $("power-confirm").textContent;
  $("power-confirm").textContent = "Checking…";
  try {
    const result = await api("/api/device-power", { method: "POST", body: JSON.stringify(body) });
    if (result.scheduled !== body.action) throw new Error("Could not confirm the power request. Check the Pi before retrying.");
    powerScheduled = true;
    $("device-restart").disabled = $("device-shutdown").disabled = true;
    $("power-status").textContent = body.action === "restart"
      ? "Restart scheduled. Reload the dashboard when this Pi is back online."
      : "Shutdown scheduled. Wait for the Pi to shut down before disconnecting power.";
    powerDialog.close();
    $("device-power").scrollIntoView({ block: "nearest" });
  } catch (error) {
    $("power-error").textContent = error.message || "Check the Pi before retrying.";
  } finally {
    controls.forEach(el => { el.disabled = false; });
    $("power-confirm").textContent = label;
    if (powerDialog.open) $("power-password").focus();
  }
};

document.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
$("audio-form").addEventListener("submit", (event) => { event.preventDefault(); saveSection("audio", "audio-save-state"); });
$("volume-slider").addEventListener("input", () => {
  $("volume-value").textContent = `${$("volume-slider").value}%`;
});
$("volume-slider").addEventListener("change", () => saveLiveAudio("volume_percent", numberValue("volume-slider")));
$("network-form").addEventListener("submit", (event) => { event.preventDefault(); saveSection("network", "network-save-state"); });
$("audio-interface").addEventListener("change", () => {
  const adapter = (state.status?.network?.available_adapters || []).find((item) => item.name === $("audio-interface").value);
  if (adapter && state.role === "sender") {
    setInput("discovery-interface", adapter.name);
    setInput("discovery-subnet", adapter.subnet);
  }
});
$("discovery-interface").addEventListener("change", () => {
  const adapter = (state.status?.network?.available_adapters || []).find((item) => item.name === $("discovery-interface").value);
  if (adapter) {
    setInput("audio-interface", adapter.name);
    setInput("discovery-subnet", adapter.subnet);
  }
});
$("runtime-form").addEventListener("submit", (event) => { event.preventDefault(); saveSection("system"); });
$("refresh-button").addEventListener("click", refreshAll);
$("logs-refresh").addEventListener("click", refreshLogs);
$("start-button").addEventListener("click", () => serviceAction("start"));
$("stop-button").addEventListener("click", () => serviceAction("stop"));
$("restart-button").addEventListener("click", () => serviceAction("restart"));
refreshAll();
window.setInterval(() => {
  if (!$("app-shell").hidden) refreshStatus().catch(() => {
    renderWifi(null);
    if (powerScheduled) {
      $("connection-dot").classList.remove("connected");
      $("connection-label").textContent = "Dashboard offline";
      $("service-status").classList.remove("is-running", "is-stopped");
      $("service-status").querySelector("span").textContent = "Pi unreachable";
    }
  });
  if (!$("view-audio").hidden) refreshAudioDevices();
}, 8000);
window.setInterval(() => {
  if (!$("app-shell").hidden && state.role === "sender") refreshReceivers();
}, 15000);
window.setInterval(() => {
  if (!$("app-shell").hidden && !$("view-audio").hidden) refreshLevel();
}, 500);


// Bluetooth UI uses textContent for names received from nearby devices.
function btElement(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function btButton(text, callback, disabled = false) {
  const button = btElement("button", "button button-secondary", text);
  button.type = "button";
  button.disabled = disabled;
  button.addEventListener("click", callback);
  return button;
}
let bluetoothBusy = false;
let bluetoothQueued = 0;
let bluetoothActionQueue = Promise.resolve();
let bluetoothFetching = false;
let bluetoothSignature = "";
let promptSignature = "";
function btAction(action, values = {}) {
  bluetoothQueued++;
  const perform = async () => {
    bluetoothBusy = true;
    try {
      await api("/api/bluetooth", { method: "POST", body: JSON.stringify({ action, ...values }) });
    } catch (error) { showToast(error.message, true); }
    finally {
      bluetoothBusy = false;
      bluetoothQueued--;
      if (action !== "delay" && action !== "volume") bluetoothSignature = "";
      if (!bluetoothQueued) await refreshBluetooth();
    }
  };
  bluetoothActionQueue = bluetoothActionQueue.then(perform, perform);
  return bluetoothActionQueue;
}
function btToggle(text, checked, callback, disabled = false) {
  const label = btElement("label", "bt-toggle");
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = checked;
  input.disabled = disabled;
  input.addEventListener("change", () => callback(input.checked));
  label.append(input, document.createTextNode(text));
  return label;
}
function deviceProfile(device) {
  if (device.present === false) return "Saved device";
  const le = {
    "sink": "LE Audio receiver",
    "sink-capabilities": "LE Audio sink capabilities",
    "services": "LE Audio services",
  }[device.le_audio];
  if (device.codecs?.includes("LC3")) return device.classic ? "Classic A2DP + LE Audio (LC3)" : "LE Audio (LC3)";
  if (device.audio) return le ? "Classic A2DP + " + le : "Classic A2DP audio";
  if (le) return le;
  if (!device.services_resolved) return device.connected ? "Checking audio services…" : "Audio profile unconfirmed";
  if (device.le_audio === "gatt-only") return "BLE services · No audio output reported";
  return "No audio output reported";
}

function receiverHint(device, controller, devices = []) {
  if (controller.missing || device.present === false) return "Reconnect the original controller and device to check audio support.";
  if (device.audio) return "";
  if (!controller.powered) return "Power on this controller to check audio support.";
  if (!device.services_resolved && !device.connected) return "Connect the device to check its audio profiles.";
  if (["sink", "sink-capabilities", "services"].includes(device.le_audio) && !controller.le?.unicast)
    return controller.le?.reason || "Use an adapter that supports LE Audio unicast and pair the speaker on that adapter.";
  if (device.le_audio === "sink") return "No compatible 10 ms LC3 receiver endpoint is available. Try reconnecting the speaker.";
  if (device.le_audio === "services" || device.le_audio === "sink-capabilities")
    return "LE Audio services found. Waiting for a compatible LC3 playback endpoint.";
  if (!device.services_resolved) return "Waiting for the device to report its audio profiles.";
  if (device.le_audio === "gatt-only") {
    const reason = "This BLE connection has no audio service.";
    if (controller.radio?.classic === false) return reason + " Try a controller with Classic Bluetooth.";
    // Names can suggest a separate entry, but cannot establish audio support or identity.
    const name = device.name.replace(/\s+BLE$/i, "").trim();
    const matches = devices.filter((d) => d.controller === device.controller && d.present && d.classic &&
      d.name === name && d.address !== device.address);
    if (matches.length === 1) {
      const speaker = matches[0];
      return reason + ` For audio, see “${speaker.name}” (${speaker.address}) on this controller.`;
    }
    const target = name && name !== device.name ? `“${name}”` : "a separate audio entry";
    return reason + ` Put the speaker in pairing mode and look for ${target} using “Classic only”.`;
  }
  return "No compatible audio output. Put the speaker in pairing mode and scan with “Classic only” for its audio entry.";
}

function btRange(label, accessible, min, max, step, value, format) {
  const field = btElement("div", "field volume-panel bitrate-field");
  const heading = btElement("div", "volume-heading");
  const output = btElement("output", "");
  const input = btElement("input", "");
  Object.assign(input, { type: "range", min, max, step, value });
  input.setAttribute("aria-label", accessible);
  const refresh = () => {
    output.value = format(input.valueAsNumber);
    input.setAttribute("aria-valuetext", output.value);
  };
  input.addEventListener("input", refresh);
  refresh();
  heading.append(btElement("span", "", label), output);
  field.append(heading, input);
  return { field, input };
}

function controllerRates(controller) {
  const details = btElement("details", "bt-rates");
  details.append(btElement("summary", "", "Bitrate presets"),
    btElement("p", "fine-print", "Approximate stereo rates at 48 kHz. Each preset applies to all speakers using that codec on this controller. Applying changes briefly reconnects its outputs."));
  const fields = btElement("div", "form-grid");
  const changes = {};
  const apply = btButton("Apply bitrates", () => {
    apply.disabled = true;
    btAction("bitrates", { controller: controller.address, bitrates: changes });
  }, true);
  for (const [codec, { value, modes }] of Object.entries(controller.bitrates)) {
    const keys = Object.keys(modes);
    const { field, input } = btRange(codec, `${codec} bitrate on ${controller.name}`, 0, keys.length - 1, 1,
      keys.indexOf(value), (i) => `≈ ${modes[keys[i]]} kbps`);
    const scale = btElement("div", "timing-scale");
    for (const name of keys) scale.append(btElement("span", "", name));
    input.addEventListener("input", () => {
      const mode = keys[input.valueAsNumber];
      if (mode === value) delete changes[codec];
      else changes[codec] = mode;
      apply.disabled = !Object.keys(changes).length;
    });
    field.append(scale);
    fields.append(field);
  }
  details.append(fields, apply);
  return details;
}

function speakerCodec(device, identity, unavailable) {
  const grid = btElement("div", "form-grid bt-codec-grid");
  const field = btElement("div", "field");
  const select = btElement("select", "bt-codec");
  select.setAttribute("aria-label", `Codec for ${device.name}`);
  select.add(new Option("Auto · negotiate on connection", "auto"));
  for (const name of device.codecs || []) select.add(new Option(name, name));
  if (device.codec && device.codec !== "auto" && !device.codecs?.includes(device.codec)) {
    const saved = new Option(`${device.codec} · unavailable`, device.codec);
    saved.disabled = true;
    select.add(saved);
  }
  select.value = device.codec || "auto";
  select.disabled = unavailable || (!device.codecs?.length && select.value === "auto");
  select.addEventListener("change", () => {
    const codec = select.value;
    select.blur();
    btAction("codec", { ...identity, codec });
  });
  field.append(btElement("strong", "", "Speaker codec"), select, btElement("small", "bt-codec-status"));
  const buffer = btRange("Playback buffer", `Playback buffer for ${device.name}`, 20, 200, 10, device.buffer_ms ?? 200, ms);
  buffer.input.className = "bt-buffer";
  buffer.input.disabled = unavailable;
  buffer.input.addEventListener("change", () => {
    const buffer_ms = buffer.input.valueAsNumber;
    buffer.input.blur();
    btAction("buffer", { ...identity, buffer_ms });
  });
  buffer.field.append(btElement("small", "", "20–200 ms requested. Lower it for less delay or raise it if playback breaks up."));
  grid.append(field);
  if (device.active_codec === "LC3" || device.codec === "LC3" || device.classic === false) {
    grid.append(btElement("p", "fine-print", "LE Audio uses 10 ms LC3 frames. The speaker and controller negotiate the transport settings."));
  } else grid.append(buffer.field);
  return grid;
}

function renderBluetooth(data) {
  state.bluetooth = data;
  $("bluetooth-status").textContent = data.error || (!data.available ? "Bluetooth service is unavailable." : data.controllers.length ? "Choose a controller below. Scans stop automatically after 60 seconds." : "No Bluetooth controllers detected. Check USB connection and adapter drivers.");
  updateTopology();
  updateSignalPath();
  const promptKey = JSON.stringify(data.prompts || []);
  if (promptKey !== promptSignature) {
    promptSignature = promptKey;
    $("bluetooth-prompts").replaceChildren();
    for (const prompt of data.prompts || []) {
      const panel = btElement("section", "panel bt-prompt");
      panel.append(btElement("strong", "", `Pair ${prompt.name}`));
      panel.append(btElement("p", "fine-print", `Controller ${prompt.controller}`));
      const text = { pin: "Enter the device PIN", passkey: "Enter the numeric passkey", confirm: `Does the device show ${prompt.value}?`, authorize: "Allow this pairing request?", display: `Enter this code on the device: ${prompt.value}` };
      panel.append(btElement("p", "", text[prompt.kind]));
      const input = document.createElement("input");
      input.type = "text";
      input.autocomplete = "off";
      input.setAttribute("aria-label", text[prompt.kind]);
      if (prompt.kind === "passkey") input.inputMode = "numeric";
      input.maxLength = prompt.kind === "pin" ? 16 : 6;
      if (["pin", "passkey"].includes(prompt.kind)) panel.append(input);
      const actions = btElement("div", "bt-toolbar");
      if (prompt.kind !== "display") actions.append(btButton("Confirm", () => btAction("answer", { id: prompt.id, accept: true, value: input.value })));
      actions.append(btButton("Cancel pairing", () => btAction("answer", { id: prompt.id, accept: false })));
      panel.append(actions);
      $("bluetooth-prompts").append(panel);
      // A prompt can appear while another dashboard section is open.
      if ($("view-bluetooth").hidden) showToast(`Bluetooth pairing needs attention: ${prompt.name}. Open Bluetooth.`);
    }
  }
  const signature = JSON.stringify({ controllers: data.controllers, devices: (data.devices || []).map(({ meter, dropped, underruns, audio_diagnostic, volume, delay_ms, reported_delay_ms, ...device }) => device) });
  const interacting = $("bluetooth-controllers").contains(document.activeElement) && ["INPUT", "SELECT"].includes(document.activeElement.tagName);
  if (signature !== bluetoothSignature && !interacting && !bluetoothBusy) {
    bluetoothSignature = signature;
    $("bluetooth-controllers").replaceChildren();
    const controllers = [...(data.controllers || [])];
    for (const device of data.devices || []) {
      if (!controllers.some((controller) => controller.address === device.controller)) controllers.push({ address: device.controller, name: "Disconnected controller", hardware: "Reconnect this adapter to manage its devices", missing: true });
    }
    for (const controller of controllers) {
      const panel = btElement("section", "panel bt-controller");
      const head = btElement("div", "bt-controller-head");
      const copy = btElement("div", "");
      copy.append(btElement("span", "eyebrow", "BLUETOOTH CONTROLLER"), btElement("h3", "", controller.name), btElement("p", "", `${controller.hardware} · ${controller.address}${controller.hci ? ` · ${controller.hci}` : ""}`));
      if (controller.le?.reason) copy.append(btElement("p", "", controller.le.reason));
      const powerStatus = controller.recovering ? "Recovering…" : controller.missing ? "Unavailable" : controller.powered ? "Powered on" : "Powered off";
      head.append(copy, btElement("span", `bt-status-pill${controller.powered ? " connected" : ""}`, powerStatus));
      panel.append(head);
      const base = { controller: controller.address };
      const toolbar = btElement("div", "bt-toolbar");
      toolbar.append(btButton(controller.powered ? "Power off" : "Power on", () => btAction("power", { ...base, enabled: !controller.powered }), controller.missing));
      if (controller.can_recover && !controller.powered && !controller.recovering) {
        toolbar.append(btButton("Recover controller", () => {
          if (window.confirm(`Reset and power on ${controller.name} (${controller.address})? Saved pairings and speaker settings will be kept.`)) {
            btAction("recover", base);
          }
        }));
      }
      const transport = document.createElement("select");
      transport.setAttribute("aria-label", `Scan type for ${controller.name}`);
      for (const [value, text] of [["auto", "Classic + BLE"], ["bredr", "Classic only"], ["le", "BLE only"]]) {
        const option = new Option(text, value); transport.add(option);
      }
      if (controller.scanning) transport.value = controller.scan_transport || "auto";
      transport.disabled = !controller.powered || controller.scanning;
      toolbar.append(transport, btButton(controller.scanning ? "Stop scan" : "Scan for devices", () => btAction("scan", { ...base, enabled: !controller.scanning, transport: transport.value }), !controller.powered));
      toolbar.append(btButton("Rename controller", () => {
        const name = window.prompt("Name for this controller", controller.name);
        if (name !== null) btAction("rename", { ...base, name });
      }, controller.missing));
      head.append(toolbar);
      if (controller.recovering) {
        const progress = btElement("p", "fine-print", "Resetting the built-in Bluetooth controller and waiting for it to power on…");
        progress.setAttribute("role", "status");
        panel.append(progress);
        toolbar.querySelectorAll("button, select").forEach((control) => { control.disabled = true; });
        continue;
      }
      if (controller.error) panel.append(btElement("p", "bt-error", controller.error));
      if (controller.codec_fallback) panel.append(btElement("p", "bt-error", "Bluetooth restarted with basic codec settings. Check the service log."));
      if (Object.keys(controller.bitrates || {}).length) panel.append(controllerRates(controller));
      const devices = btElement("div", "bt-devices");
      for (const device of (data.devices || []).filter((item) => item.controller === controller.address).sort((a, b) => Number(b.paired) - Number(a.paired) || a.name.localeCompare(b.name))) {
        const card = btElement("article", "bt-device volume-panel");
        card.dataset.btKey = device.key;
        const identity = { ...base, address: device.address };
        const deviceHead = btElement("div", "bt-device-head");
        const deviceCopy = btElement("div", "bt-device-info");
        const title = btElement("div", "bt-device-title");
        title.append(btElement("h4", "", device.name), btElement("span", "bt-status-pill bt-device-status"));
        deviceCopy.append(title, btElement("p", "", `${device.address} · ${deviceProfile(device)}${device.battery != null ? ` · Battery ${device.battery}%` : ""}`));
        deviceHead.append(deviceCopy);
        card.append(deviceHead);
        const controls = btElement("div", "bt-toolbar");
        const unavailable = Boolean(controller.missing || device.present === false || !controller.powered || device.busy);
        if (!device.paired) controls.append(btButton("Pair & connect", () => btAction("pair", identity), unavailable));
        if (device.paired) controls.append(btButton(device.connected ? "Disconnect" : "Connect", () => btAction(device.connected ? "disconnect" : "connect", identity), unavailable));
        if (device.busy === "Pair") controls.append(btButton("Cancel pairing", () => btAction("cancel", identity)));
        if (device.saved && (controller.missing || device.present === false)) {
          controls.append(btButton("Remove from PAMR", () => {
            if (window.confirm(`Remove ${device.name} from PAMR on ${device.controller}? This clears saved settings and automatic reconnect. Any Linux pairing remains and may reappear when the controller returns.`)) {
              btAction("remove-saved", identity);
            }
          }, Boolean(device.busy)));
        } else if (device.paired || device.saved) controls.append(btButton("Forget device", () => {
          if (window.confirm(`Forget ${device.name} on ${controller.name}? You will need to pair it again.`)) btAction("forget", identity);
        }, Boolean(device.busy || controller.missing)));
        if (device.paired) {
          const options = btElement("div", "bt-options");
          const reason = receiverHint(device, controller, data.devices);
          const disabled = controller.missing || device.present === false || (Boolean(reason) && !device.enabled);
          const receiver = btToggle("Use as audio receiver", device.enabled, (enabled) => btAction("output", { ...identity, enabled }), disabled);
          if (reason) {
            const hint = btElement("p", "fine-print bt-receiver-hint", reason);
            hint.id = "bt-hint-" + device.key.replace(/[^a-zA-Z0-9]/g, "");
            receiver.querySelector("input").setAttribute("aria-describedby", hint.id);
            card.append(hint);
            if (device.le_audio === "gatt-only" && controller.radio?.classic !== false && !unavailable) {
              controls.append(btButton("Scan for Classic audio", () =>
                btAction("scan", { ...base, enabled: true, transport: "bredr" }), controller.scanning));
            }
          }
          options.append(receiver);
          options.append(btToggle("Reconnect automatically", device.reconnect, (enabled) => btAction("reconnect", { ...identity, enabled }), controller.missing));
          deviceHead.append(options);
        }
        deviceHead.append(controls);
        const error = btElement("p", "bt-error bt-device-error", device.error || "");
        error.hidden = !device.error;
        card.append(error);
        const diagnostic = btElement("p", "fine-print bt-audio-diagnostic");
        diagnostic.hidden = true;
        if (device.paired && device.audio) {
          card.append(speakerCodec(device, identity, unavailable || device.present === false));
          const layout = btElement("div", "volume-layout");
          const volume = btElement("div", "volume-control");
          const heading = btElement("div", "volume-heading");
          const output = btElement("output", "bt-volume-value", `${device.volume}%`);
          heading.append(btElement("span", "", "Receiver volume"), output);
          const slider = document.createElement("input");
          slider.className = "bt-volume-slider";
          slider.type = "range"; slider.min = "0"; slider.max = "200"; slider.step = "1"; slider.value = device.volume;
          slider.disabled = controller.missing;
          slider.setAttribute("aria-label", `Volume for ${device.name}`);
          slider.addEventListener("input", () => { output.textContent = `${slider.value}%`; });
          slider.addEventListener("change", () => btAction("volume", { ...identity, volume: Number(slider.value) }));
          const scale = btElement("div", "volume-scale");
          for (const text of ["Mute", "100% normal", "200% boost"]) scale.append(btElement("span", "", text));
          volume.append(heading, slider, scale, diagnostic);
          const meter = $("view-audio").querySelector(".level-meter").cloneNode(true);
          meter.querySelectorAll("[id]").forEach((node) => node.removeAttribute("id"));
          meter.setAttribute("aria-label", `Output level for ${device.name}`);
          const delay = delayControl("Added delay", device.delay_ms ?? 0,
            (delay_ms) => btAction("delay", { ...identity, delay_ms }), "",
            controller.missing || device.present === false, `Added delay · ${device.name}`);
          layout.append(volume, delay.field, meter);
          card.append(layout);
        } else {
          card.append(diagnostic);
        }
        devices.append(card);
      }
      if (!devices.childElementCount) devices.append(btElement("p", "", "No devices yet. Power on this controller, put your device into pairing mode, then scan."));
      panel.append(devices);
      $("bluetooth-controllers").append(panel);
    }
  }
  document.querySelectorAll("[data-bt-key]").forEach((card) => {
    const device = (data.devices || []).find((item) => item.key === card.dataset.btKey);
    if (!device) return;
    // Keep live state fresh even while a focused slider/select defers rebuilding controls.
    const status = card.querySelector(".bt-device-status");
    status.textContent = device.busy || (device.connected ? "Connected" : device.paired ? "Paired · disconnected" : device.present === false ? "Unavailable" : "Discovered");
    status.classList.toggle("connected", device.connected);
    const error = card.querySelector(".bt-device-error");
    error.textContent = device.error || device.codec_error || "";
    error.hidden = !error.textContent;
    const codecStatus = card.querySelector(".bt-codec-status");
    if (codecStatus) {
      const adapter = data.controllers.find((item) => item.address === device.controller);
      const preset = adapter?.bitrates?.[device.active_codec];
      const bitrate = preset && device.rate === 48000 && device.channels === 2
        ? `≈ ${preset.modes[preset.value]} kbps preset` : "";
      const format = [device.active_codec, device.rate && `${device.rate / 1000} kHz`,
        device.channels === 2 ? "stereo" : device.channels === 1 ? "mono" : "", bitrate].filter(Boolean).join(" · ");
      codecStatus.textContent = format
        ? `${device.running ? "Playing" : "Negotiated"} · ${format}${device.codecs?.length === 1 ? " · Only shared codec" : ""}`
        : device.connected && device.codecs?.includes("LC3")
          ? "LC3 available. Enable audio to negotiate playback."
          : "Connect this speaker to check shared codecs.";
    }
    const diagnostic = card.querySelector(".bt-audio-diagnostic");
    diagnostic.textContent = `Audio gaps: ${device.underruns || 0} · Dropped blocks: ${device.dropped || 0}${device.audio_diagnostic ? ` · ${device.audio_diagnostic}` : ""}`;
    diagnostic.hidden = !device.enabled;
    const delay = card.querySelector(".delay-control");
    if (delay) {
      const input = delay.querySelector("input");
      if (!bluetoothQueued && input !== document.activeElement) {
        input.value = device.delay_ms ?? 0;
        delay.querySelector("output").value = ms(input.value);
        input.setAttribute("aria-valuetext", ms(input.value));
      }
      const report = device.reported_delay_ms > 0
        ? `Bluetooth reports ${ms(device.reported_delay_ms)} transport delay. This excludes other playback delays.`
        : "No Bluetooth delay reported.";
      delay.querySelector("small").textContent = report;
    }
    const slider = card.querySelector(".bt-volume-slider");
    if (slider && slider !== document.activeElement && !bluetoothBusy) {
      slider.value = device.volume;
      card.querySelector(".bt-volume-value").textContent = `${device.volume}%`;
    }
    const meter = device.meter || {};
    card.querySelectorAll(".level-fill").forEach((fill, index) => {
      const peak = meter.available ? meter.peaks[index] : 0;
      const db = peak > 0 ? 20 * Math.log10(peak) : -48;
      fill.style.setProperty("--level", `${Math.max(0, Math.min(100, (db + 48) / 48 * 100))}%`);
    });
    const indicator = card.querySelector(".clip-indicator");
    if (indicator) {
      indicator.classList.toggle("is-clipping", Boolean(meter.available && meter.clipping));
      indicator.textContent = !meter.available ? "—" : meter.clipping ? "CLIP" : "OK";
      const peak = Math.max(...(meter.peaks || [0, 0]));
      card.querySelector(".level-caption").textContent = !meter.available ? "Waiting for audio…" : peak > 0 ? `${Math.max(-48, 20 * Math.log10(peak)).toFixed(1)} dBFS` : "Below −48 dBFS";
    }
  });
}
async function refreshBluetooth() {
  if (bluetoothFetching) return;
  bluetoothFetching = true;
  try { renderBluetooth(await api("/api/bluetooth")); }
  catch (error) { $("bluetooth-status").textContent = error.message; }
  finally { bluetoothFetching = false; }
}
refreshBluetooth();
window.setInterval(() => {
  if (!document.hidden) refreshBluetooth();
}, 1500);

const wifiForm = $("wifi-form");
const wifiList = $("wifi-list");
const wifiAdapter = $("wifi-adapter");
const wifiFeedback = $("wifi-feedback");
if (location.hash === "#wifi") setView("network");

function selectWifi() {
  const manual = !wifiList.value;
  $("wifi-manual").hidden = !manual;
  $("wifi-ssid").required = manual;
  const open = (manual ? $("wifi-security").value : wifiList.selectedOptions[0].dataset.security) === "Open";
  $("wifi-secret").hidden = open;
  $("wifi-password").required = !open;
  $("wifi-password").value = "";
  wifiFeedback.textContent = "";
}

wifiList.onchange = $("wifi-security").onchange = selectWifi;
wifiAdapter.onchange = () => {
  wifiList.options.length = 1;
  selectWifi();
};

async function wifiAction(action) {
  if (!$("wifi-user").reportValidity() || !$("wifi-login").reportValidity() || $("wifi-join").disabled) return;
  const join = action === "join";
  const option = wifiList.selectedOptions[0];
  const ssid = wifiList.value || $("wifi-ssid").value;
  if (join && !window.confirm("Connect this Pi to " + ssid + "? Wi-Fi may disconnect. Keep Ethernet connected.")) return;
  const body = { action, adapter: wifiAdapter.value, username: $("wifi-user").value.trim(), loginPassword: $("wifi-login").value };
  if (join) {
    Object.assign(body, { ssid, hidden: !wifiList.value, password: $("wifi-password").value,
      security: wifiList.value ? option.dataset.security : $("wifi-security").value });
    $("wifi-password").value = "";
  }
  const controls = Array.from(wifiForm.elements);
  controls.forEach(el => { el.disabled = true; });
  wifiFeedback.textContent = join ? "Connecting and waiting for an IP address…" : action === "enable" ? "Enabling Wi-Fi…" : "Scanning nearby networks…";
  try {
    const result = await api("/api/wifi", { method: "POST", body: JSON.stringify(body) });
    if (action === "enable") {
      wifiFeedback.textContent = "Wi-Fi enabled. Wait a few seconds, then scan for networks.";
      return;
    }
    if (join) {
      $("wifi-login").value = "";
      wifiFeedback.textContent = "Connected to " + ssid + " on " + result.adapter + ". Saved for startup. ";
      const link = document.createElement("a");
      link.href = "http://" + result.address + ":8080/";
      link.textContent = "Open dashboard at " + result.address;
      wifiFeedback.append(link);
      refreshStatus().catch(() => {});
    } else {
      wifiList.options.length = 1;
      for (const item of result.networks) {
        const entry = new Option(item.ssid + " · " + item.security + " · " + item.strength + "%", item.ssid);
        entry.dataset.security = item.security;
        entry.disabled = item.security === "Unsupported";
        wifiList.add(entry);
      }
      wifiList.selectedIndex = Math.max(0, Array.from(wifiList.options).findIndex(o => o.value && !o.disabled));
      selectWifi();
      wifiFeedback.textContent = result.networks.length ? "Choose a network from the list." : "No networks found. Try again or enter the name manually.";
    }
  } catch (error) {
    wifiFeedback.textContent = error.message || "Check the Ethernet connection and try again.";
  } finally {
    controls.forEach(el => { el.disabled = false; });
  }
}
$("wifi-scan").onclick = () => wifiAction("scan");
$("wifi-enable").onclick = () => wifiAction("enable");
wifiForm.onsubmit = event => { event.preventDefault(); wifiAction("join"); };
