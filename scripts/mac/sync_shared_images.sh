#!/bin/zsh
# Keeps the Mac's "Shared Images" folder and the Brain's Desktop/"Shared Images" folder in sync, both ways.
# Run by launchd when the Mac folder changes and every minute (to pick up files added on the Brain).
# Files are only ever added or updated, never deleted: to remove a file, delete it on both machines.
# New Robinhood screenshots that reach the Brain become a portfolio automatically (the paper trader reads each
# picture once); a Mac notification reports the result.
SHARE="$HOME/Shared Images"
REMOTE='brain:Desktop/Shared\ Images/'
LOCK="${TMPDIR:-/tmp}/shared-images-sync.lock"
SSHOPTS=(-o BatchMode=yes -o ConnectTimeout=10)
notify() { /usr/bin/osascript -e "display notification \"${1//\"/\\\"}\" with title \"TheBrain Paper Trader\"" >/dev/null 2>&1; }
field() { /usr/bin/python3 -c "import sys,json; d=json.load(sys.stdin); print($1)" 2>/dev/null; }
brain_status() { /usr/bin/ssh $SSHOPTS brain 'curl -s -m 10 127.0.0.1:8765/api/portfolio/auto-build'; }

/bin/mkdir "$LOCK" 2>/dev/null || exit 0                 # one run at a time
trap '/bin/rmdir "$LOCK" 2>/dev/null' EXIT
/bin/mkdir -p "$SHARE"
/bin/sleep 3                                               # let copies into the folder finish
setopt nullglob
for f in "$SHARE"/*.(heic|HEIC); do                        # iPhone photos: add a JPEG copy the Brain can read
  [[ -e "${f%.*}.jpg" ]] || /usr/bin/sips -s format jpeg "$f" --out "${f%.*}.jpg" >/dev/null
done
before=$(brain_status | field 'd.get("at") or ""')
pushed=$(/usr/bin/rsync -a -u -e "/usr/bin/ssh $SSHOPTS" --exclude '.DS_Store' -i "$SHARE/" "$REMOTE" 2>&1)
if (( $? )); then
  echo "$(date '+%F %T') push failed: $pushed"
  exit 1                                                   # the Brain is off or unreachable: try again later
fi
/usr/bin/rsync -a -u -e "/usr/bin/ssh $SSHOPTS" --exclude '.DS_Store' "$REMOTE" "$SHARE/" 2>/dev/null
new=$(print -r -- "$pushed" | /usr/bin/grep -E '^<f' | /usr/bin/grep -ciE '\.(png|jpe?g|webp)$')
(( new )) || exit 0
echo "$(date '+%F %T') shared $new new picture(s) with the Brain"
notify "Shared $new picture(s) with the Brain. If they're Robinhood screenshots, it's building the portfolio now."
for i in {1..90}; do                                       # wait up to 15 minutes for the portfolio result
  /bin/sleep 10
  s=$(brain_status) || continue
  [[ $(print -r -- "$s" | field 'd.get("at") or ""') == "$before" ]] && continue
  state=$(print -r -- "$s" | field 'd["state"]')
  [[ "$state" == "reading" || -z "$state" ]] && continue
  msg=$(print -r -- "$s" | field 'd["message"]')
  echo "$(date '+%F %T') $state: $msg"
  case "$state" in
    done) notify "Portfolio ready. $msg";;
    needs_review) notify "The screenshots need a quick review in the app (nothing was built or guessed): press Review and fix.";;
    *) notify "Problem reading the pictures: $msg";;
  esac
  exit 0
done
