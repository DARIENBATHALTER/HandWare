#!/usr/bin/env python3
"""pair.py -- run once, in a Terminal window on the server: introduces HandWare to your PlayStation 5.

  1. Sony's own sign-in page opens in the browser. The password goes to Sony and nowhere else.
  2. The page it ends on is blank or says "redirect". Its address is pasted here; it is good for one use.
  3. From that Sony tells us the number of the account, which is all that is kept from the sign-in.
  4. The PS5 shows an eight-digit code; it is typed here, and the PS5 gives this computer a key
     (~/.handware/playstation/ps5.json, readable by you alone).
The sign-in is the way of chiaki-ng's scripts/psn-account-id.py, and what it says to Sony is read from there."""
import base64, json, os, re, subprocess, sys, urllib.error, urllib.parse, urllib.request

HOME = os.path.expanduser("~/.handware/playstation")
TOOL = os.path.join(HOME, "gsplay")
THEIRS = os.path.join(HOME, "src", "scripts", "psn-account-id.py")
BACK = "https://remoteplay.dl.playstation.net/remoteplay/redirect"


def theirs():
    """(program number, its word, the sign-in page, the token address) out of chiaki-ng's script"""
    t = open(THEIRS, encoding="utf-8").read()
    one = lambda name: re.search(name + r'\s*=\s*"([^"]+)"', t).group(1)
    who = one("CLIENT_ID")
    return who, one("CLIENT_SECRET"), one("LOGIN_URL").replace("{}", who), one("TOKEN_URL")


def sony(url, who, word, body=None):
    r = urllib.request.Request(url, body, {"Authorization": "Basic " + base64.b64encode((who + ":" + word).encode()).decode()})
    try:
        with urllib.request.urlopen(r, timeout=20) as f:
            return json.load(f)
    except urllib.error.HTTPError as e:
        sys.exit("Sony said no (%d). The address works only once and only for a short while: run this again." % e.code)
    except (OSError, ValueError):
        sys.exit("Sony's sign-in could not be reached.")


def account(address, who, word, token):
    code = urllib.parse.parse_qs(urllib.parse.urlparse(address.strip()).query).get("code", [""])[0]
    if not code:
        sys.exit("There is no code in that address. It should begin with " + BACK)
    t = sony(token, who, word, urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": BACK}).encode())
    a = sony(token + "/" + urllib.parse.quote(t.get("access_token", ""), safe=""), who, word)
    if "user_id" not in a:
        sys.exit("Sony did not say which account that is.")
    return base64.b64encode(int(a["user_id"]).to_bytes(8, "little")).decode()


def main():
    if not os.path.exists(TOOL):
        sys.exit("The PlayStation helper is not built yet. Run ./install and choose PlayStation, or run playstation/build.sh.")
    if subprocess.run([TOOL, "find"], stderr=subprocess.DEVNULL).returncode:
        sys.exit("I can't see a PS5 that is awake. Turn it on, and check Settings > System > Remote Play > Enable Remote Play.\n"
                 "If macOS asks whether HandWare PlayStation may use the local network, say yes and run this again.")
    who, word, login, token = theirs()
    print("I see the PS5.\n\nSign in on the page that opens, with the account you play on.\n"
          "When it is blank or says \"redirect\", copy its whole address and paste it here.\n")
    subprocess.run(["open", login])
    number = account(input("Address: "), who, word, token)
    print("\nOn the PS5: Settings > System > Remote Play > Link Device. It shows eight digits.\n")
    pin = input("Code: ")
    sys.exit(subprocess.run([TOOL, "pair", os.path.join(HOME, "ps5.json"), number], input=pin.strip().encode() + b"\n").returncode)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nNothing was changed.")
