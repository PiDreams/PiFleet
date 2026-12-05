# PiFleet

One page for every Raspberry Pi and Linux server on your network, with a login.

- **SSH** hosts need nothing installed on them beyond a working key.
- **Agent** hosts (`pifleet-agent.py`) work behind NAT, a firewall, or with no key at all.
- One Python file, standard library only, no database. Runs on a Pi Zero.

## Files

| File | What it is |
| --- | --- |
| `pifleet.py` | the server and the dashboard |
| `pifleet-agent.py` | the reporter for hosts the server can't reach |
| `pifleet.service` | systemd unit for the server |
| `pifleet-agent.service` | systemd unit for the agent |

## Try it

```bash
python3 pifleet.py --demo    # five fake hosts, password "pifleet", 127.0.0.1:8080
python3 pifleet.py           # the real thing; prints a login password on first run
```

Demo mode writes nothing to disk, so it is safe to run anywhere.

## Agent

```bash
python3 pifleet-agent.py --server http://192.168.1.5:8080 --token <token>
```

Press **Add agent** in the dashboard to get the token; `--once` sends a single report.

## systemd

```bash
sudo cp pifleet.service /etc/systemd/system/
sudo systemctl enable --now pifleet
```

`pifleet.service` expects the clone at `/home/pi/PiFleet`, and `pifleet-agent.service`
expects the agent at `/opt/pifleet`; change `WorkingDirectory` and `ExecStart` if yours
live elsewhere. The reboot and shutdown buttons need passwordless sudo for
exactly two commands, `/usr/bin/systemctl reboot` and `/usr/bin/systemctl poweroff`.

Full documentation: SSH keys, the sudoers rule, agents and the API are on
<https://pidreams.xyz/pifleet/>.
