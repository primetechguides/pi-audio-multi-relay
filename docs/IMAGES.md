# Flash Pi Audio Multi Relay

These two 64-bit Raspberry Pi OS Lite images target Pi 3, Pi 4, Pi 5 and Zero 2 W.
Use a spare card for the first test. Writing an image erases the selected drive.
Keep any working cards as a backup.

The source checkout contains the image builder and first-boot wizard. To get
the flashable files, [build the images on Linux](#build-on-linux) or download
the compressed images and matching menu helper if provided with a release.

## Choose a role in Raspberry Pi Imager

1. Put the helper and one or both images in the same writable folder.
   Leave the images compressed as `.img.xz`. On Windows double-click `Create-Windows-Menu.cmd`.
   On Linux run `sh Create-Linux-Menu.sh` in that folder.
2. Open `pamr.rpi-imager-manifest` with Raspberry Pi Imager. You can also open
   **App Options → Content Repository → Edit → Use custom file**, select
   `pamr-imager.json` and choose **Apply & Restart**.
3. Select your Pi. Under **OS**, choose **PAMR Sender** for the audio source
   or **PAMR Receiver** for an output. This is a local list. To restore
   the standard list, choose **Raspberry Pi (default)** under Content Repository.
4. Select the spare card. In **Customisation**, create a unique administrator
   username and password. Keep `pamr` and `pamr-web` free for the service
   accounts. Configure Wi-Fi and country if using wireless, or plug in Ethernet.
   Enable SSH if you plan to manage the Pi remotely.
5. Set a unique hostname. For example, use `pamr-sender-a` and
   `pamr-receiver-a-0001` for group A. The wizard can fill in the group and ID
   from these names. For another receiver use `pamr-receiver-a-0002`.
6. Check the selected drive, write the card and let Imager finish verification.
   Repeat for each Pi.

**OS → Use custom** also writes either compressed image directly. Imager may
skip customisation when you select a bare file. In that case use a keyboard
and display to create the local account on first boot, and connect Ethernet.
Use the manifest for a headless setup. Neither image includes a shared login.

## First boot

1. Connect the network and power. Audio hardware is optional. Allow a few
   minutes for Raspberry Pi OS to initialise. The standard Lite build includes
   the extra ARM packages and installs them from the card. The build from source
   installs those packages during pi-gen stage 2.
2. Open `http://<Pi-IP>:8080/` or the hostname you set in Imager, for example
   `http://pamr-receiver-a-0001.local:8080/`. The router's client list can
   show the assigned IP. The setup form opens directly over HTTP. Use a
   trusted LAN because the administrator password travels unencrypted.
3. Choose the working group and a unique ID for each receiver. Leave
   **Audio network** on **Automatic** or select the adapter that should carry audio.
4. Enter the administrator login and choose when to set up audio.
   - **Later** — Leave **Capture device** (sender) or **Playback device**
     (receiver) on **Please Select** and click **Finish setup**. The dashboard
     starts and audio stays off, even after a reboot. When the USB device is
     connected, open **Audio → Device routing**, choose the device and click
     **Save audio settings**. This starts the audio service.
   - **Now** — Pick a device and click **Save & start**. Use **Refresh devices**
     if you just connected it. Setup tests 48 kHz stereo audio. If the test fails,
     you can retry or return to **Please Select** to finish without audio.
5. Open the dashboard on port 8080 at the new hostname or the same IP address.
   Pair optional speakers in **Bluetooth**. Check **Overview** for the receiver
   on the sender and play a known source. Restart each test Pi when convenient
   and confirm it returns to the dashboard with the same identity.

The two roles can share a group. Each receiver needs a different ID within
that group. Avoid running a test card with the same identity as a live Pi.
Use a trusted network for port 8080. Normal audio controls are
accessible without a login once setup completes.

For a first boot that stalls, check the local console or SSH.

```sh
sudo systemctl status pamr-firstboot.service
sudo journalctl -b -u pamr-firstboot.service --no-pager
sudo systemctl status pi-audio-multi-relay-webui.service
```

After setup, `/etc/pamr/image-configured` prevents the wizard from running
again. An inactive first-boot unit is expected at this point.

## Moving the images

Imager uses absolute file URLs. Run the helper again after moving the folder,
changing computers or adding the other role. Keep the original image filenames.
You only need the matching release's helper and the image files.

| Platform | Run in the image folder | Requires |
| --- | --- | --- |
| Windows | Double-click `Create-Windows-Menu.cmd` | Windows PowerShell |
| Linux | `sh Create-Linux-Menu.sh` | Python 3 |

The helper checks the SHA-256 of each matching image, writes the icons and
creates `pamr-imager.json` and `pamr.rpi-imager-manifest` beside the images.
If verification fails, replace the affected image or check the helper version
before loading a menu. Use **Content Repository → Edit → Use custom file**
to load the generated JSON and keep Imager customisation available.

## Build on Linux

From the project root on Ubuntu or Debian with Python 3.10+, reserve about
12 GB of free space. For the regular build, install tools once and run the
builder as your normal user.

```sh
sudo apt-get install python3 apt curl e2fsprogs xz-utils
python3 -m deploy.image.build --version v1.0.0-rc3
(cd dist/pamr && sha256sum -c SHA256SUMS)
```

Both images should report `OK`. The images and menu helpers are in
`dist/pamr/`. Use the helper for the computer running Imager.

The builder verifies the SHA-256 of the official Raspberry Pi OS Lite image
dated 18 December 2026 (Trixie, arm64), built with
[pi-gen](https://github.com/RPi-Distro/pi-gen/tree/ac7da68984dee90bee0e581a3dd2af067ec824bd).
It copies the boot partition unchanged, uses the image's package keys and
installed package database to resolve missing dependencies, and adds PAMR to
the ext4 partition without mounts, Docker or loop devices. A cached, matching
Lite `.img` or `.img.xz` can be passed with `--base`. Package indexes are live,
so builds on different days can include different dependency versions.

### Rebuild Lite with pi-gen

Use a dedicated Linux builder with loop devices, root access and ample free
space. A native ARM64 machine is preferable. Follow the pinned upstream
pi-gen dependency instructions. On a non-ARM machine, binfmt must support
running ARM64 binaries inside a chroot. From the project root run:

```sh
deploy/image/pi-gen.sh v1.0.0-rc3
```

This fetches the pinned revision, adds PAMR dependencies to stage 2 and
builds one common Lite base using pi-gen. The same image builder then adds
the two roles separately. The temporary pi-gen work tree is printed and kept
for debugging. The normal output is in `dist/pamr`. The optional
`--pi-gen-image` input is intended only for your own trusted pi-gen builds.

## Distributing images

For a downloadable release, attach both `.img.xz` files, `SHA256SUMS`,
`Create-Linux-Menu.sh` and `Create-Windows-Menu.cmd` from the same build.
Keep the generated local menus on the machine that created them. They contain
absolute paths. Each user generates a new menu by running the matching helper.

For a hosted list, run this from the output directory with your HTTPS folder.

```sh
python3 manifest.py --base-url https://example.org/pamr/v1.0.0-rc3/
```

Host the two images, both SVG icons, checksums and generated `pamr-imager.json`
together. Choose **Use custom URL** and enter the full URL of the JSON file.
The local `.rpi-imager-manifest` continues to use local files. Inclusion in
Raspberry Pi’s default public catalogue requires separate review.

- [Raspberry Pi Imager documentation](https://www.raspberrypi.com/documentation/computers/imager.html)
- [Local manifest support](https://github.com/raspberrypi/rpi-imager/tree/main/doc/local_json)
- [Community image submission](https://www.raspberrypi.com/news/how-to-add-your-own-images-to-imager/)
