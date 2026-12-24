#!/bin/sh
# Shows the NeatLogs daily digest once a day. "fetch" prepares it in the background; "show" prints it when it is ready.
# Does nothing without the NeatLogs CLI, after today's digest was shown, or after `neatlogs digest daily off`.
dir="${XDG_CONFIG_HOME:-$HOME/.config}/neatlogs"
shown=$(cat "$dir/digest-day" 2>/dev/null)
if [ "$shown" = off ] || [ "$shown" = "$(date +%F)" ] || [ ! -r "$dir/cli-entry" ]; then exit 0; fi
{ read -r node; read -r entry; } < "$dir/cli-entry"
if [ ! -x "$node" ] || [ ! -f "$entry" ]; then exit 0; fi
if [ "$1" = show ]; then "$node" "$entry" digest daily --hook 2>/dev/null; fi
"$node" "$entry" digest daily --fetch >/dev/null 2>&1 </dev/null &
exit 0
