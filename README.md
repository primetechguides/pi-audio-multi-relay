# Pi Audio Multi Relay

Send live stereo audio from one Raspberry Pi to several others over your local
network. Connect an audio interface to the sender, then use a receiver in each
room. A browser dashboard on each Pi lets you choose audio devices, adjust
volume and delay, and pair Bluetooth speakers.

![Audio flows from a source through a capture adapter to the sender Pi, then over LAN or Wi-Fi to a receiver Pi and its speakers](./img/PAMR-Signal-Path.png)

## Install from the prebuilt ZIP

**Download [pamr.zip](https://mega.nz/file/1o1jGSCC#8BOZM5x3314kMR7-2TdCdU0FNUt2bD9z53fXCiFQ8H0) from MEGA.**
The ZIP includes both the sender and receiver images. You’ll need
[Raspberry Pi Imager](https://www.raspberrypi.com/software/) on your computer
and one microSD card per Pi. See [What you need](#what-you-need) for supported
Pi models, audio hardware and network requirements.

1. **Extract `pamr.zip`.** On Windows, right-click the ZIP and choose
   **Extract All**. Open the extracted folder and leave both `.img.xz` files
   compressed.

2. **Create the Imager menu.** In the extracted folder, double-click
   `Create-Windows-Menu.cmd` on Windows. On Linux, open a terminal in that
   folder and run `sh Create-Linux-Menu.sh`. Wait for the image checks to finish.
   Run this step even if a menu is already present, so it points to the files
   on your computer.

   ![Windows File Explorer with Create-Windows-Menu.cmd selected beside the two compressed images](./img/install_1.png)

3. **Open the menu.** Double-click `pamr.rpi-imager-manifest` in the same
   folder to launch Raspberry Pi Imager.

   ![The generated pamr.rpi-imager-manifest file selected in the extracted folder](./img/install_2.png)

4. **Choose your Pi.** Under **Device**, select the model you’re setting up.

   ![Raspberry Pi Imager showing Pi 5, Pi 4, Pi 3 and Zero 2 W in the Device list](./img/install_3.png)

5. **Choose a role.** Under **OS**, select **PAMR Sender** for the Pi connected
   to your audio source or **PAMR Receiver** for a Pi that plays the audio.

   ![The Imager OS list with PAMR Sender and PAMR Receiver](./img/install_4.png)

6. **Write the card.** Under **Storage**, select the microSD card.
   **Writing erases the selected drive.** In **Customisation**, give each Pi
   a unique hostname, create an administrator account and set up Wi-Fi if
   needed. Check the drive again, then let Imager write and verify the card.

7. **Finish setup.** Insert the card, connect Ethernet if needed and power on
   the Pi. Wait a few minutes, then open `http://<Pi-IP>:8080/` on your
   trusted LAN. You can find the Pi’s IP address in your router’s device list.
   Choose the same working group on every Pi and a different ID for each
   receiver. Enter the administrator username and password you set in Imager.

   Select an audio device and click **Save & start**. To connect it later,
   leave the device on **Please Select** and click **Finish setup**. When
   ready, choose it under **Audio → Device routing** and click **Save audio settings**.

Repeat from step 3 for each additional Pi. If Imager doesn’t open the menu,
see [how to load the menu manually](docs/IMAGES.md#choose-a-role-in-raspberry-pi-imager).

## Other installation options

To build your own sender and receiver images, follow the
[Linux build guide](docs/IMAGES.md#build-on-linux).

### Existing Raspberry Pi OS installation

From the project directory, run the command for that Pi.

**Sender**

```sh
sudo sh install-sender.sh
```

**Receiver**

```sh
sudo sh install-receiver.sh
```

Open `http://<Pi-IP>:8080/` to finish setup. You can select the audio device later.

## What you need

- One Pi for the sender and one or more for playback. The 64-bit images target
  Raspberry Pi Zero 2 W, 3, 4 and 5. Start with Ethernet where available,
  particularly when using Bluetooth alongside Wi-Fi.
- A capture device on the sender and a playback device on each receiver.
  Choose ALSA devices that support 48 kHz, stereo, signed 16-bit PCM. A USB
  audio interface is a good starting point. The Zero 2 W needs a USB OTG
  adapter for a standard USB plug.
- A shared IPv4 network. For automatic discovery, keep the Pis on the same
  subnet and allow multicast DNS. Audio uses UDP port 5004 by default.

| Role | What it does | Example dashboard |
| --- | --- | --- |
| Sender | Captures one ALSA input and streams it to every receiver in its group | `http://pamr-sender-a.local:8080/` |
| Receiver | Buffers incoming audio and plays it through a selected ALSA output | `http://pamr-receiver-a-0001.local:8080/` |

> **Use a trusted LAN.** Anyone who can reach the dashboard can control audio
> without signing in. Setup, Wi-Fi changes and device power controls require a
> local administrator account. HTTP sends those credentials in plain text.
> The UDP audio stream is also unencrypted and unauthenticated. Keep the
> dashboard and audio ports off the public internet.

### USB audio examples

| USB 3.5 mm output | USB 3.5 mm line input | USB optical input |
| :---: | :---: | :---: |
| <img src="img/usb_3.5mm.jpg" height="130" alt="USB adapter with a 3.5 mm audio output jack"> | <img src="img/usb_line_in.jpg" height="130" alt="USB-C audio adapter with separate 3.5 mm line input, microphone and headphone jacks"> | <img src="img/usb_optical.jpg" height="130" alt="USB audio capture adapter with a TOSLINK port marked SPDIF IN"> |
| **Receiver.** Connect powered speakers or an amplifier. | **Sender.** Connect the stereo line output of your audio source. | **Sender.** Connect an optical S/PDIF source set to stereo PCM. |

For analogue capture, choose an adapter with a dedicated stereo line input.

## Tune the audio

- **Volume** on the sender affects every receiver. Receiver volume affects
  only that Pi. Reduce gain if a meter shows **CLIP**.
- **Network codec** in the sender's Audio tab controls the whole group.
  PCM is the uncompressed default at 1,536 kbps for 48 kHz stereo. For
  lower bandwidth, update every receiver first, then try Opus at 160 kbps.
  The slider runs from 32 to 320 kbps in steps of 16 (up to 256 for mono).
  Opus uses 48 kHz and 2.5, 5, 10 or 20 ms packets. Older receivers can
  only play PCM. Updated receivers automatically detect the network codec,
  bitrate and packet period. Local audio devices still use 16-bit PCM.
- **Timing & buffers** defaults to 5 ms packets and a 15 ms ALSA buffer on
  each Pi. The receiver buffers 50 ms of audio before playback and allows
  up to 100 ms in its queue. On the sender, set **Packet period** from
  0.5 to 30 ms for PCM.
  Update all receivers before going above 7.5 ms at 48 kHz stereo. Each
  30 ms block uses four UDP datagrams and requires at least 60 ms of ALSA
  buffering. A missing part can silence the entire block.
  Increase jitter prefill if packets arrive late. Larger buffers
  add latency. The Pi's built-in **Headphones** output uses at least 30 ms of
  ALSA buffering to cover brief delays in playback. Other outputs keep your
  saved buffer preference.
- **Automatic recovery** keeps playback close to live audio after an interruption.
  After 250 ms without a usable packet, the receiver looks for three consecutive
  packets from the same stream, skips bursts of delayed audio and rebuilds the
  selected jitter prefill. The `resyncs` count in **Recent activity** includes
  these recoveries. Your saved delay and buffer settings stay the same.
- **Bluetooth** supports Classic A2DP speakers and compatible LE Audio
  receivers on either role. Select the controller, scan, then choose **Pair &
  connect**. Keep a local ALSA device configured. If **Use as audio receiver**
  is disabled, check the explanation below it. For a speaker with a separate
  BLE entry, put it in pairing mode and scan with **Classic only**.
  The speaker's **Speaker codec** dropdown offers only shared codecs. Auto
  keeps the negotiated codec until reconnection. A saved preference applies
  when the speaker is available for playback. Check the active codec below
  the dropdown.
- **LE Audio (LC3)** is experimental. If your BLE entry has no audio service,
  choose **Scan for Classic audio** to find a separate speaker entry.
- **Bitrate presets** on each controller adjust SBC, LDAC or MP3 where
  supported. Values are estimates. Applying changes briefly reconnects all
  outputs on that adapter. If multiple speakers drop blocks, try SBC with
  the low preset or spread the speakers across controllers. A2DP
  playback buffers are independent per speaker. Start at 200 ms and reduce
  in 10 ms steps if playback is stable. The buffer request is separate from
  added delay and does not measure end-to-end latency.
- **Output delay** helps align rooms. Play a repeating click and add delay
  to the outputs you hear first. Bluetooth latency varies by device.

## Configuration and troubleshooting

The installer preserves `/etc/pamr/config.json` on subsequent runs. Use the
dashboard to change existing settings. See the [example configuration](config.example.json)
for the available fields. The installer stores backups of changed files under
`/var/backups/pi-audio-multi-relay/`.

| Symptom | First check |
| --- | --- |
| Dashboard opens but audio is stopped | Select and save a device under **Audio → Device routing**. |
| Receiver missing from the sender | Check the group letter, active network adapter and discovery subnet. Alternatively, add the receiver's IP under **Network → Static sender targets**. |
| Packets arrive but playback is silent | Check both volume controls and the selected playback device. Look for ALSA errors in the receiver log. |
| Audio breaks up when Bluetooth is active | Try Ethernet or 5 GHz Wi-Fi where supported, then check late packets and buffer settings. |

Run the relevant commands on the affected Pi.

```sh
sudo systemctl status 'pi-audio-multi-relay-*.service' --no-pager
sudo journalctl -b -u pi-audio-multi-relay-sender.service -n 30
sudo journalctl -b -u pi-audio-multi-relay-receiver.service -n 30
sudo journalctl -b -u pi-audio-multi-relay-bluetooth.service -n 30
```

Before sharing logs, remove any credentials, network names and device
addresses. Include your Pi model, OS version, audio interface and which
role is affected.

## License

Copyright (c) 2026 Pi Audio Multi Relay contributors.

You may use, modify and redistribute Pi Audio Multi Relay under the
[GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`).
The software comes without warranty.
