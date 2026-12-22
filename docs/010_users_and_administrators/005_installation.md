# Installation

You need Linux with systemd, `curl` and administrator privileges. Choose **one** installation method per application:

- **GitHub:** use this before the first PyPI release. [Install UMA](https://upmyapp.readthedocs.io/#install-uma) on each computer.
- **PyPI:** once the packages are published, the release installers below can install UMA for you.

Use UMA 0.5.0+ for Sanea and 0.4.0+ for Sanex. To upgrade UMA, run `uma self-update`. Review the proposed changes before confirming.

## Install Sanea on your computer or home server

From GitHub:

```bash
uma up gh:sanecmp/sanea --with gh:sanecmp/sanelib
```

From PyPI:

```bash
curl -fsSL https://raw.githubusercontent.com/sanecmp/sanea/main/install.sh | sh
```

Follow the prompts to create an administrator account. On the same computer, open [https://localhost:8443/](https://localhost:8443/) and sign in.

To sign in from another computer or resolve a certificate warning, [set up browser access](030_maintenance.md#browser-access).

## Install Sanex on each computer you want to connect

Sanex requires Debian-based Linux (x86-64) with GNOME, logind and AccountsService.

From GitHub:

```bash
uma up gh:sanecmp/sanex --with gh:sanecmp/sanelib
```

From PyPI:

```bash
curl -fsSL https://raw.githubusercontent.com/sanecmp/sanex/main/install.sh | sh
```

Sanex starts after registration. If Sanea runs on a different computer, allow incoming **TCP 8443** and **UDP 62117** on the Sanea server from your home network only.

Both applications install **Sanelib** automatically. Only [developers](../020_developers/010_development.md#sanelib) need to install it separately.

[Connect your first computer and set limits →](010_setup.md)
