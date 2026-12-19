"use strict";

const $ = id => document.getElementById(id);
let receiver = false;

function deviceHint() {
  const selected = $("device").value;
  const missing = $("device").options.length === 1;
  $("hardware").textContent = selected
    ? "Setup will test this device and start audio."
    : (missing ? "No audio device detected. " : "") +
      "You can finish setup now and select a device later in Audio → Device routing.";
  $("save").textContent = selected ? "Save & start" : "Finish setup";
}

function identity() {
  const group = $("group").value;
  const id = $("id").value.trim().toLowerCase();
  const valid = !receiver || /^[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?$/.test(id);
  $("id").setCustomValidity(valid ? "" : "Use letters, numbers and internal hyphens.");
  $("identity").textContent = valid
    ? "New hostname · pamr-" + (receiver ? "receiver-" + group + "-" + id : "sender-" + group)
    : "Enter a unique receiver ID using letters, numbers and internal hyphens.";
}

async function load() {
  $("message").textContent = "";
  $("save").disabled = $("refresh").disabled = true;
  try {
    const response = await fetch("/api/setup", {cache: "no-store"});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    receiver = data.role === "receiver";
    $("host").textContent = data.hostname;
    $("title").textContent = receiver ? "Set up receiver" : "Set up sender";
    $("intro").textContent = receiver
      ? "Match your sender’s group and give each receiver a unique ID."
      : "Choose the same working group on every receiver that should get this audio.";
    $("receiver").hidden = !receiver;
    $("direction").textContent = receiver ? "Playback device" : "Capture device";
    if (!$("group").options.length) {
      for (const letter of "abcdefghijklmnopqrstuvwxyz") $("group").add(new Option(letter.toUpperCase(), letter));
      const match = data.hostname.match(receiver ? /^pamr-receiver-([a-z])-(.+)$/ : /^pamr-sender-([a-z])$/);
      if (match) {
        $("group").value = match[1];
        if (receiver) $("id").value = match[2];
      }
    }
    const old = $("device").value;
    $("device").replaceChildren(new Option("Please Select", ""));
    for (const name of data.devices) {
      const label = name === data.preferred ? name + " (suggested)" : name;
      $("device").add(new Option(label, name));
    }
    if (data.devices.includes(old)) $("device").value = old;
    deviceHint();
    const adapter = $("interface").value;
    $("interface").replaceChildren(new Option("Automatic", ""));
    for (const item of data.adapters) {
      $("interface").add(new Option(item.name + " · " + item.address, item.name));
      if (item.name === adapter) $("interface").value = adapter;
    }
    identity();
    $("setup").hidden = false;
    $("save").disabled = false;
  } catch (error) {
    $("message").textContent = error.message + ". Reload this page to retry.";
  } finally {
    $("refresh").disabled = false;
  }
}

$("id").oninput = $("group").onchange = identity;
$("device").onchange = deviceHint;
$("refresh").onclick = load;
$("setup").onsubmit = async event => {
  event.preventDefault();
  if ($("save").disabled) return;
  const body = JSON.stringify({
    group: $("group").value, receiverId: $("id").value.trim(), interface: $("interface").value,
    device: $("device").value, username: $("user").value.trim(), loginPassword: $("password").value
  });
  $("password").value = "";
  $("message").textContent = "";
  $("save").textContent = $("device").value ? "Testing audio and starting services…" : "Setting up the dashboard…";
  const controls = Array.from($("setup").elements);
  controls.forEach(el => { el.disabled = true; });
  try {
    const result = await fetch("/api/setup", {
      method: "POST", headers: {"Content-Type": "application/json"}, body
    });
    const data = await result.json();
    if (!result.ok || !data.hostname) throw new Error(data.error || "Check the Pi and reload.");
    $("title").textContent = "Setup complete";
    $("intro").hidden = $("setup").hidden = true;
    $("installed").textContent = data.hostname + ".local";
    $("next-step").hidden = Boolean($("device").value);
    const host = location.hostname.endsWith(".local") ? data.hostname + ".local" : location.hostname;
    $("open").href = "http://" + host + ":8080/";
    $("ready").hidden = false;
  } catch (error) {
    $("message").textContent = error.message;
    deviceHint();
    controls.forEach(el => { el.disabled = false; });
    $("password").focus();
  }
};
load();
