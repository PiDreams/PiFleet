# PiFleet website

The `website` branch: the published site for **pifleet.pidreams.xyz**. `main` holds the
app itself.

```
index.html      documentation: what it is, install, hosts, agents, security, specs
demo/           the dashboard with sample hosts (static, nothing runs)
assets/site.css the whole theme
404.html        not found
CNAME           pifleet.pidreams.xyz
```

Publishing: Settings -> Pages -> Source: deploy from a branch, branch `website`, folder
`/ (root)`. Then point DNS `pifleet` -> `pidreams.github.io` and tick Enforce HTTPS.

No build step: the files are the site. Edit and push, Pages rebuilds.
