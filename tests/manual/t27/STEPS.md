# An RPM updated outside the app

Uses `t20-app-1.rpm` and `t20-app-2.rpm` from `tests/manual/t20/build.sh <new folder>`.
Stop if any screen or command names a package other than `t20-app`.

1. Install `t20-app-1.rpm` with Landed.
2. In a terminal: `sudo dnf upgrade <folder>/t20-app-2.rpm`. Only `t20-app` may be listed.
3. Return to Landed. The row shows version 2 and "Updated by the system", with Uninstall.
4. Uninstall it there. The question names only `t20-app`, version 2.
