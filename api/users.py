"""Manage accounts.  docker compose exec api python users.py add alice
   add <name>      create user (asks for password; or pipe it via --password-stdin)
                   --allow-short  accept a password shorter than 8 chars (explicit owner request)
   passwd <name>   change password
   del <name>      delete user
   list"""
import getpass, sys, time
from contextlib import closing
from argon2 import PasswordHasher
import app as lcc

ph = PasswordHasher()

def read_pw(stdin: bool) -> str:
    if stdin:
        return sys.stdin.readline().rstrip("\n")
    a = getpass.getpass("password: "); b = getpass.getpass("again: ")
    if a != b: sys.exit("passwords differ")
    return a

def main(argv):
    lcc.init_db()
    if not argv: sys.exit(__doc__)
    cmd, *rest = argv
    stdin = "--password-stdin" in rest
    allow_short = "--allow-short" in rest
    rest = [r for r in rest if r not in ("--password-stdin", "--allow-short")]
    with closing(lcc.db()) as c, c:
        if cmd == "list":
            for r in c.execute("SELECT username, created FROM users ORDER BY id"):
                print(r["username"], time.strftime("%Y-%m-%d", time.localtime(r["created"])))
        elif cmd in ("add", "passwd") and rest:
            pw = read_pw(stdin)
            if not pw: sys.exit("empty password")
            if len(pw) < 8 and not allow_short: sys.exit("password must be >= 8 chars (or pass --allow-short)")
            if cmd == "add":
                c.execute("INSERT INTO users(username, pw_hash, created) VALUES(?,?,?)",
                          (rest[0], ph.hash(pw), time.time()))
            else:
                if not c.execute("UPDATE users SET pw_hash=? WHERE username=?",
                                 (ph.hash(pw), rest[0])).rowcount: sys.exit("no such user")
                c.execute("DELETE FROM logins WHERE user_id=(SELECT id FROM users WHERE username=?)", (rest[0],))
            print("ok")
        elif cmd == "del" and rest:
            c.execute("DELETE FROM logins WHERE user_id=(SELECT id FROM users WHERE username=?)", (rest[0],))
            print("deleted" if c.execute("DELETE FROM users WHERE username=?", (rest[0],)).rowcount else "no such user")
        else:
            sys.exit(__doc__)

if __name__ == "__main__":
    main(sys.argv[1:])
