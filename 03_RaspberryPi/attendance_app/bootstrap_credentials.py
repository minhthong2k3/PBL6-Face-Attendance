"""Remove the bootstrap password slip belonging to one original seed account."""

import json
import os
from pathlib import Path
import tempfile


def bootstrap_username(db, account_id):
    account = db.execute(
        """SELECT a.username FROM accounts a JOIN account_audit l ON l.detail=a.id
           WHERE a.id=? AND a.role='employee' AND l.actor='local_bootstrap'
             AND l.action='account_created'""", (account_id,)
    ).fetchone()
    if not account:
        return
    original = account["username"]
    for row in db.execute("SELECT detail FROM account_audit WHERE action='account_updated' ORDER BY id"):
        edit = json.loads(row["detail"])
        if edit["account_id"] == account_id:
            original = edit["before"]["username"]
            break
    return original


def remove_bootstrap_credentials(database_path, original):
    path = Path(database_path).parent / "TAI_KHOAN_KHOI_TAO.txt"
    if not original or not path.is_file():
        return
    blocks = path.read_text(encoding="utf-8").split("\n\n")
    def belongs_to_seed(block):
        lines = block.splitlines()
        return (len(lines) == 3 and lines[1].strip().casefold() == f"username: {original}".casefold()
                and lines[2].strip().startswith("Password:"))
    retained = [block for block in blocks if not belongs_to_seed(block)]
    if len(retained) == len(blocks):
        return
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".bootstrap-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write("\n\n".join(retained))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)
