# Final test of RPM support

You type the passwords. Do part A in a **virtual machine** with Fedora KDE, never on your
own computer. Note what you see at each step, also when it is as expected.

## Prepare

On your computer, from the project folder:

1. Build the test packages: `tests/manual/t20/build.sh ~/t20-packages`
2. Pack the app: `git archive --prefix=landed/ -o ~/t20-packages/app.tar.gz HEAD`
3. Offer the folder to the virtual machine only:
   `python3 -m http.server 8020 --bind 127.0.0.1 --directory ~/t20-packages`
   With QEMU's standard user network, the machine reaches it at `http://10.0.2.2:8020`.
   Stop it with Ctrl+C when the files are copied.

In the virtual machine:

1. Download all the files into `~/t20`, and unpack `app.tar.gz` there.
2. Install what the app needs: `sudo dnf install python3-pyside6 python3-rpm squashfs-tools bubblewrap`
3. Refresh the package lists that the app reads: `sudo dnf makecache`
4. Get a small signed package: `cd ~/t20 && dnf download hello`
5. **Take a snapshot**, so that you can go back.
6. Start the app: `cd ~/t20/landed && /usr/bin/python3 -m app_installer`

## Part A: in the virtual machine

| # | Do this | Expected |
|---|---|---|
| 1a | Drop the `hello` package, install it, then uninstall it | The signature is shown as trusted, no tick needed. A password is asked for each time. The list is empty at the end |
| 1b | Drop `t20-app-1.rpm` | "Not signed". Install stays disabled until "I trust this file" is ticked. After the install it is listed |
| 1c | Uninstall it | The question names only `t20-app`. `rpm -q t20-app` says it is not installed |
| 2a | Drop `t20-app-1.rpm` again, and dismiss the password prompt | "Cancelled". Not installed, not listed |
| 2b | Again, with a wrong password three times | It says that administrator rights were not granted. Not installed, not listed |
| 3 | `sudo dnf install ~/t20/t20-base-1.rpm`, then drop `t20-base-2.rpm` and install it | It says that the package was already there. It is updated (`rpm -q t20-base` shows 2) and **not** listed |
| 4 | Install `t20-app-1.rpm` with the app, then `sudo dnf install ~/t20/t20-needs-1.rpm`, then uninstall `t20-app` in the app | Refused before any password, naming `t20-needs` |
| 5 | `sudo dnf remove t20-needs`. Click Uninstall for `t20-app` and leave the password prompt open. In a terminal run `sudo dnf install ~/t20/t20-needs-1.rpm`. Then type the password in the prompt | It fails, naming `t20-needs`. Both packages are still installed, and `t20-app` is still listed |
| 6 | Drop `t20-replaces-1.rpm` | Blocked: it would replace `t20-base` |
| 7 | Drop `t20-slow-1.rpm` and install it. While it waits (60 seconds), run `pkill -9 -f 'python3 -m app_installer'`. Start the app again and use Clean up | Clean up first says that the package manager is still working. After a minute it finishes, and `t20-slow` is either listed and installed, or neither |
| 8 | Uninstall `t20-slow`. Run `sudo dnf install ~/t20/t20-slow-1.rpm` in a terminal, and meanwhile drop `t20-app-2.rpm` and install it | It waits or reports an error. At the end, the list agrees with `rpm -q t20-app` |
| 9 | Restart the machine | Network, login screen and desktop work |

## Part B: on your own computer

Only if part A passed completely.

1. `sudo dnf makecache`, then `dnf download hello` in a new folder.
2. If `rpm -q hello` says it is not installed, install it with the app, then uninstall it.
3. `rpm -q hello` says again that it is not installed.

