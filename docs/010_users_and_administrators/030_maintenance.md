# Maintenance

## Browser access

1. On your home network, point the name `sanea` to the server’s IP address using local DNS or your computer’s `hosts` file.
2. Copy the public certificate `/opt/sanea/state/pki/ca.crt` from the server over a trusted connection. Import it as a trusted certificate authority in your browser. Keep all `.key` files on the server.
3. Open [https://sanea:8443/](https://sanea:8443/). The certificate covers `sanea` and `localhost`, not an IP address.

If Sanex cannot find Sanea, check that the network allows devices to communicate and the server accepts TCP 8443 and UDP 62117. Do not expose these ports to the internet.

## Troubleshooting

- **Computer offline:** Sanex keeps enforcing the last settings and sends activity reports when it reconnects.
- **Application still running:** Open **Computers → Log** for that computer. Sanex can count a background process even when there is no window to close.
- **Counters reset:** If the database is damaged, Sanex restores a valid backup or starts counting from zero if none is available. Check the log for the outcome.
- **Missing tray icon:** Enable the GNOME AppIndicator extension, then sign out and back in.

For local diagnostics, run `uma diag sanea` on the server or `uma diag sanex` on the connected computer.

## Updates

Back up your data and keys first. For GitHub builds, repeat the [GitHub installation command](005_installation.md) on each computer. For PyPI releases, run `uma up sanea` on the server and `uma up sanex` on each connected computer.

To install a published Sanex version across all allowed computers, open **Computers → Commands**, enter the exact Sanex version and select **Schedule update**. Check the results on the same page.

## Backups and removal

`uma down` removes the application **and its data**. Before removal, stop the service and copy these files outside the installation directory:

- **Sanea:** `/opt/sanea/state`, `/opt/sanea/generated` and `/opt/sanea/.env.local` if present.
- **Sanex:** `/opt/sanex/private`, including registration keys and unsent activity reports.

Restrict access to backups. They contain private keys.
