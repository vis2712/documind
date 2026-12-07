# Extra sites for Caddy

Caddy (see `../Caddyfile` and `../docker-compose.prod.yml`) is the server's only public door, on ports 80 and 443.
To serve another app from the same server under its own name, with its own free HTTPS certificate:

1. Put the app's web container on the shared `edge` network, with an alias, for example `actionpilot-web`.
2. Point a DNS name at the server (for example a second DuckDNS name).
3. Add a site file here, for example `actionpilot.caddy`:

   ```
   actionpilot-yourname.duckdns.org {
   	encode zstd gzip
   	reverse_proxy actionpilot-web:80
   }
   ```

4. Reload Caddy, with no downtime: `docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile`

Site files (`*.caddy`) are specific to one server, so git ignores them.
