"""Deterministic policy gate.

Read-only commands are allowed freely during investigation/verification.
Any mutation is only allowed as an exact step of a plan that a human approved.
A denylist of catastrophic operations applies always, even to approved plans.
This module is enforced in code before any SSH subprocess is started.
"""
import re
import shlex

from .journal import log_event


class PolicyDenied(Exception):
    pass


READ_ONLY_BINARIES = {
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "wc", "sort", "uniq",
    "cut", "tr", "pwd", "echo", "true", "false", "stat", "file", "readlink",
    "realpath", "namei", "du", "df", "free", "uptime", "vmstat", "iostat",
    "uname", "hostname", "id", "whoami", "groups", "w", "who", "last", "lastlog",
    "ps", "pstree", "pidof", "pgrep", "ss", "netstat", "lsof", "dmesg",
    "journalctl", "find", "getent", "which", "whereis", "diff", "cmp",
    "md5sum", "sha256sum", "sha1sum", "lsattr", "getfacl", "lsblk", "blkid",
    "findmnt", "pg_isready", "pg_lsclusters", "dpkg", "apt-cache", "date",
    "sleep", "base64", "strings", "nl", "column", "jq",
}

SYSTEMCTL_READ_VERBS = {
    "status", "show", "cat", "is-active", "is-enabled", "is-failed", "is-system-running",
    "list-units", "list-unit-files", "list-timers", "list-sockets", "list-jobs",
    "list-dependencies", "list-machines", "help", "get-default",
}
SYSTEMCTL_MUTATING_VERBS = {
    "start", "stop", "restart", "reload", "reload-or-restart", "try-restart",
    "enable", "disable", "reenable", "preset", "mask", "unmask", "daemon-reload",
    "daemon-reexec", "edit", "set-property", "reset-failed", "kill", "isolate",
    "rescue", "emergency", "default", "poweroff", "reboot", "halt", "suspend",
    "hibernate", "hybrid-sleep", "force-reload", "link", "revert",
}

# Keywords that must never appear as SQL mutations in read-only queries.
SQL_WRITE_KEYWORDS = re.compile(
    r"(?i)\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|COPY|"
    r"CALL|DO|LOCK|VACUUM|ANALYZE|REINDEX|CLUSTER|REFRESH|COMMENT|SECURITY|"
    r"SET\s+ROLE|SET\s+SESSION|DISCARD|NOTIFY|LISTEN|UNLISTEN|PREPARE|EXECUTE|"
    r"DEALLOCATE|IMPORT|MERGE)\b"
)

SHELL_CHAIN_TOKENS = {";", "&&", "||", "&", ">", ">>", "<", "<<", "<<<", "(", ")", "{", "}", "\n"}

# Protected host locations: changing them can lock the operator out of the host
# or disable the agent's own audit/safety. Always forbidden, even in a plan.
PROTECTED_PATH_PATTERNS = [
    r"/etc/ssh(?:/|\b)",
    r"/root/\.ssh(?:/|\b)",
    r"/home/[^/\s]+/\.ssh(?:/|\b)",
    r"/etc/sudoers",
    r"/etc/shadow",
    r"/etc/passwd",
    r"/etc/group",
    r"/var/log/agent",
    r"/opt/agent",
]

FORBIDDEN_BINARIES_MUTATION = {
    "sh", "bash", "dash", "zsh", "ksh", "csh", "fish", "eval", "source",
    "perl", "ruby", "php", "node", "deno", "lua",
}
FORBIDDEN_INTERPRETER_FLAGS = re.compile(r"(?i)(python[0-9.]*\s+-c\b|perl\s+-e\b|ruby\s+-e\b|node\s+-e\b)")


def log_denied(task_id, actor, command, reason):
    log_event(task_id, actor, "command", f"[DENIED] {command}\nReason: {reason}", exit_code=126)


def _tokenize(command: str):
    if not isinstance(command, str) or not command.strip():
        raise PolicyDenied("empty command")
    if "\x00" in command:
        raise PolicyDenied("NUL byte in command")
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError as e:
        raise PolicyDenied(f"cannot parse command: {e}")


def _strip_sudo(tokens):
    """Return (used_sudo, remaining_tokens) or raise for unsafe sudo forms."""
    if not tokens or tokens[0] != "sudo":
        return False, tokens
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            i += 1
            break
        if t in ("-u", "-g", "--user", "--group"):
            if i + 1 >= len(tokens):
                raise PolicyDenied("sudo option without value")
            i += 2
            continue
        if t.startswith("-"):
            # Only harmless sudo flags are accepted.
            if t in ("-n", "-H", "-E", "-S", "-k", "-K", "-P", "-i", "-s", "-l"):
                if t in ("-i", "-s"):
                    raise PolicyDenied("interactive sudo shell is not allowed")
                i += 1
                continue
            # --preserve-env=..., -uuser
            if t.startswith("--preserve-env") or re.match(r"^-u\S+$", t):
                i += 1
                continue
            raise PolicyDenied(f"unsupported sudo flag: {t}")
        break
    if i >= len(tokens):
        # e.g. `sudo -l`
        if any(t in ("-l", "--list") for t in tokens[1:]):
            return True, []
        raise PolicyDenied("sudo without command")
    return True, tokens[i:]


def _check_read_segment(tokens):
    used_sudo, tokens = _strip_sudo(tokens)
    if not tokens:
        return
    # Reject env assignments as first token.
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        raise PolicyDenied("environment assignment is not read-only")
    cmd = tokens[0]
    base = cmd.rsplit("/", 1)[-1]
    args = tokens[1:]

    if base not in READ_ONLY_BINARIES and base not in {
        "sudo", "systemctl", "service", "nginx", "psql", "curl", "ip", "crontab", "timedatectl"
    }:
        raise PolicyDenied(f"command '{base}' is not in the read-only allowlist")

    if base == "find":
        for a in args:
            if a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls") or \
               a.startswith(("-fprint", "-exec", "-ok")):
                raise PolicyDenied(f"find option {a} is not read-only")
    elif base == "crontab":
        if not args or "-l" not in args:
            raise PolicyDenied("only 'crontab -l' is allowed")
        if any(a in ("-r", "-e", "-i") for a in args):
            raise PolicyDenied("crontab modification is not read-only")
    elif base == "ip":
        if not args:
            raise PolicyDenied("ip without subcommand")
        allowed = {"addr", "a", "address", "route", "r", "link", "l", "neigh", "neighbor", "-br", "-j", "-s", "show", "list", "get"}
        if any(a not in allowed and not a.startswith("-") for a in args):
            raise PolicyDenied("only read-only ip subcommands are allowed")
    elif base == "systemctl":
        low = [a.lower() for a in args if not a.startswith("-")]
        if any(a in SYSTEMCTL_MUTATING_VERBS for a in low):
            raise PolicyDenied("mutating systemctl verb is not read-only")
        if low and not any(a in SYSTEMCTL_READ_VERBS or a == "failed" for a in low):
            raise PolicyDenied(f"systemctl subcommand is not read-only: {' '.join(low)}")
        if not low and "--failed" not in args and "--version" not in args:
            # plain systemctl and --failed are read-only queries
            if "--no-pager" in args or "--no-legend" in args:
                pass
    elif base == "service":
        if len(args) >= 2 and args[-1] == "status":
            return
        if "--status-all" in args:
            return
        raise PolicyDenied("only 'service NAME status' is allowed")
    elif base == "nginx":
        if not args or any(a not in ("-t", "-T", "-v", "-V", "-q") for a in args):
            raise PolicyDenied("only nginx -t/-T/-v/-V are read-only")
    elif base == "journalctl":
        for a in args:
            if a.startswith("--vacuum") or a in ("--rotate", "--flush", "--sync",
                                                  "--relinquish-var", "--smart-relinquish-var",
                                                  "--setup-keys", "--update-catalog"):
                raise PolicyDenied(f"mutating journalctl option is not read-only: {a}")
    elif base == "curl":
        _check_curl_read(args)
    elif base == "psql":
        _check_psql_read(args)
    elif base == "timedatectl":
        if args and args[0] not in ("status", "show", "list-timezones", "timesync-status"):
            raise PolicyDenied("timedatectl mutation is not read-only")
    # sudo -n true etc: covered by allowlist true/false
    return


def _check_curl_read(args):
    allow_flags_no_value = {"-s", "-S", "-k", "-i", "-I", "-v", "-f", "-L", "-G", "--silent",
                            "--show-error", "--insecure", "--include", "--head", "--verbose",
                            "--fail", "--location"}
    allow_short_no_value = set("sSkiIvfgLG")
    allow_flags_value = {"-H", "--header", "-m", "--max-time", "--connect-timeout",
                         "-w", "--write-out", "-A", "--user-agent", "--resolve"}
    short_value = set("HmwA")
    urls = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-o", "--output"):
            if i + 1 >= len(args) or args[i + 1] != "/dev/null":
                raise PolicyDenied("curl output is only allowed to /dev/null")
            i += 2
        elif a.startswith("--output="):
            if a.split("=", 1)[1] != "/dev/null":
                raise PolicyDenied("curl output is only allowed to /dev/null")
            i += 1
        elif a.startswith("-o") and len(a) > 2:
            if a[2:] != "/dev/null":
                raise PolicyDenied("curl output is only allowed to /dev/null")
            i += 1
        elif a in allow_flags_no_value:
            i += 1
        elif a in allow_flags_value:
            if i + 1 >= len(args):
                raise PolicyDenied("curl option missing value")
            i += 2
        elif a.startswith("--max-time=") or a.startswith("--connect-timeout=") or \
             a.startswith("--header=") or a.startswith("--write-out=") or a.startswith("--resolve="):
            i += 1
        elif a.startswith("-") and not a.startswith("--") and len(a) > 2:
            # combined short flags, e.g. -sk or -fsSL; if a value-taking flag is last,
            # the value is the next argument.
            cluster = a[1:]
            if all(ch in allow_short_no_value or ch in short_value for ch in cluster):
                if cluster[-1] in short_value:
                    if i + 1 >= len(args):
                        raise PolicyDenied("curl option missing value")
                    i += 2
                else:
                    i += 1
            else:
                raise PolicyDenied(f"curl flag not allowed in read-only mode: {a}")
        elif a.startswith("-"):
            raise PolicyDenied(f"curl flag not allowed in read-only mode: {a}")
        else:
            urls.append(a)
            i += 1
    if not urls:
        raise PolicyDenied("curl without URL")
    for u in urls:
        m = re.match(r"^(https?)://([^/:\s]+)", u)
        if not m:
            raise PolicyDenied("curl URL must be http(s)")
        host = m.group(2).lower().strip("[]")
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise PolicyDenied(f"curl may only access localhost, got {host}")


def _strip_sql_literals(sql: str) -> str:
    # Remove single-quoted strings and dollar-quoted strings, then double-quoted identifiers.
    s = re.sub(r"\$\$.*?\$\$", "''", sql, flags=re.S)
    s = re.sub(r"'(?:''|[^'])*'", "''", s, flags=re.S)
    s = re.sub(r'"(?:""|[^"])*"', '""', s, flags=re.S)
    return s


def validate_sql_read(sql: str):
    raw = sql.strip()
    if not raw:
        raise PolicyDenied("empty SQL")
    if raw.startswith("\\"):
        # psql meta-command; only read-only describe/list commands.
        if re.match(r"^\\[dltvsfx]\w*", raw) or raw.startswith("\\?"):
            if ";" in raw:
                raise PolicyDenied("multiple statements are not allowed")
            return
        raise PolicyDenied(f"psql meta-command not allowed: {raw[:40]}")
    cleaned = _strip_sql_literals(raw)
    if ";" in cleaned.rstrip(";"):
        raise PolicyDenied("multiple SQL statements are not allowed")
    if SQL_WRITE_KEYWORDS.search(cleaned):
        raise PolicyDenied("SQL write/DDL keyword in read-only query")
    first = cleaned.lstrip().split(None, 1)[0].upper()
    if first not in ("SELECT", "WITH", "SHOW", "EXPLAIN", "VALUES", "TABLE"):
        raise PolicyDenied(f"SQL statement not read-only: {first}")
    if first == "EXPLAIN" and re.search(r"(?i)\bANALY[ZS]E\b", cleaned):
        raise PolicyDenied("EXPLAIN ANALYZE executes the statement; not read-only")


def _check_psql_read(args):
    if any(a in ("-f", "--file", "-o", "--output", "-c") for a in args):
        pass
    if any(a in ("-f", "--file", "-o", "--output") or a.startswith("--file=") or a.startswith("--output=")
           for a in args):
        raise PolicyDenied("psql file/output options are not allowed in read-only mode")
    if any(a in ("-l", "--list") for a in args) or any(a.startswith("--list") for a in args):
        return
    sql = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-c", "--command"):
            if i + 1 >= len(args):
                raise PolicyDenied("psql -c without SQL")
            sql = args[i + 1]
            i += 2
        elif a.startswith("--command="):
            sql = a.split("=", 1)[1]
            i += 1
        elif a.startswith("-c") and len(a) > 2:
            sql = a[2:]
            i += 1
        elif a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            letters = a[1:]
            pos = letters.index("c")
            if any(ch not in "tAXq" for ch in letters[:pos]):
                raise PolicyDenied(f"psql option not allowed: {a}")
            tail = letters[pos + 1:]
            if tail:
                sql = tail
            else:
                if i + 1 >= len(args):
                    raise PolicyDenied("psql -c without SQL")
                sql = args[i + 1]
                i += 1
            i += 1
        elif a in ("-d", "--dbname", "-U", "--username", "-h", "--host", "-p", "--port", "-v", "--set", "-X", "--no-psqlrc", "-t", "--tuples-only", "-A", "--no-align", "-q", "--quiet", "-P"):
            if a in ("-v", "--set", "-P"):
                if i + 1 >= len(args):
                    raise PolicyDenied("psql option missing value")
                i += 2
            elif a in ("-X", "--no-psqlrc", "-t", "--tuples-only", "-A", "--no-align", "-q", "--quiet"):
                i += 1
            else:
                if i + 1 >= len(args):
                    raise PolicyDenied("psql option missing value")
                i += 2
        elif a.startswith("--") and "=" in a:
            i += 1
        elif a.startswith("-"):
            raise PolicyDenied(f"psql option not allowed: {a}")
        else:
            # positional dbname/user; allow
            i += 1
    if sql is None:
        raise PolicyDenied("psql in read-only mode requires -c '<SELECT ...>'")
    validate_sql_read(sql)


SAFE_REDIRECT_RE = re.compile(r"\s*(?:[12])?>\s*/dev/null(?=\s|$)|\s*2>&1(?=\s|$)")


def check_read_command(command: str):
    # Harmless output suppression (2>/dev/null, 2>&1, >/dev/null) is allowed in
    # read-only commands; the shell still executes the original command unchanged.
    validated = SAFE_REDIRECT_RE.sub("", command or "")
    tokens = _tokenize(validated)
    if not tokens:
        raise PolicyDenied("empty command")
    # No control operators / substitutions / redirections in read-only mode.
    for t in tokens:
        if t in SHELL_CHAIN_TOKENS or t in (";", "&&", "||", "&", "|&"):
            if t == "|":
                continue
            raise PolicyDenied(f"shell operator not allowed in read-only mode: {t}")
    if "$(" in validated or "`" in validated or "${" in validated:
        raise PolicyDenied("command substitution is not allowed in read-only mode")
    segments = []
    cur = []
    for t in tokens:
        if t == "|":
            if not cur:
                raise PolicyDenied("empty pipeline segment")
            segments.append(cur)
            cur = []
        else:
            cur.append(t)
    if not cur:
        raise PolicyDenied("empty pipeline segment")
    segments.append(cur)
    for seg in segments:
        _check_read_segment(seg)


def detect_psql_sql(command: str):
    """Return list of SQL passed via psql -c (best effort) or None if not a psql command."""
    try:
        tokens = _tokenize(command)
    except PolicyDenied:
        return None
    # Flatten pipeline segments
    segs = []
    cur = []
    for t in tokens:
        if t == "|":
            segs.append(cur)
            cur = []
        else:
            cur.append(t)
    segs.append(cur)
    sqls = []
    found_psql = False
    for seg in segs:
        try:
            _, rest = _strip_sudo(seg)
        except PolicyDenied:
            rest = seg
        if not rest:
            continue
        if rest[0].rsplit("/", 1)[-1] == "psql":
            found_psql = True
            args = rest[1:]
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-c", "--command"):
                    if i + 1 < len(args):
                        sqls.append(args[i + 1])
                    i += 2
                elif a.startswith("--command="):
                    sqls.append(a.split("=", 1)[1]); i += 1
                elif a.startswith("-c") and len(a) > 2:
                    sqls.append(a[2:]); i += 1
                elif a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                    letters = a[1:]
                    pos = letters.index("c")
                    tail = letters[pos + 1:]
                    if tail:
                        sqls.append(tail)
                    elif i + 1 < len(args):
                        sqls.append(args[i + 1]); i += 1
                    i += 1
                else:
                    i += 1
    return sqls if found_psql else None


def is_data_change_command(command: str) -> bool:
    sqls = detect_psql_sql(command)
    if sqls is None:
        # generic SQL client mention (e.g. psql -f script)
        if re.search(r"\bpsql\b", command):
            return True
        return False
    for sql in sqls:
        try:
            validate_sql_read(sql)
        except PolicyDenied:
            return True
    return "-f" in command or "--file" in command


def _denylist(command: str, tokens, context: str):
    low = command.lower()
    # destructive filesystem / disk operations
    if re.search(r"\b(mkfs(\.\w+)?|mke2fs|wipefs|fdisk|sfdisk|parted|sgdisk|gdisk|shred)\b", low):
        raise PolicyDenied("destructive disk operation is forbidden")
    if re.search(r"\bdd\b[^\n]*\bof=/dev/", low):
        raise PolicyDenied("writing directly to block device is forbidden")
    if re.search(r"\b(init|telinit)\s+[06]\b", low) or re.search(r"\b(shutdown|reboot|poweroff|halt)\b", low):
        raise PolicyDenied("host power/reboot operations are forbidden")
    if re.search(r"\bsystemctl\b[^\n]*\b(poweroff|reboot|halt|kexec|emergency|rescue)\b", low):
        raise PolicyDenied("host power/reboot operations are forbidden")
    if re.search(r"\b(kill\s+(-[a-z0-9]+\s+)*1\b|kill\s+-9\s+-1\b|pkill\s+.*-1\b)", low):
        raise PolicyDenied("killing init/all processes is forbidden")
    if ":(){:|:&};:" in command.replace(" ", ""):
        raise PolicyDenied("fork bomb is forbidden")
    if re.search(r"\bchmod\s+(-[a-z]*\s+)*-?R?\s*[0-7]{3,4}\s+/(?:\s|$)", low) or \
       re.search(r"\bchown\s+(-[a-z]*\s+)*-?R?\s+\S+\s+/(?:\s|$)", low):
        raise PolicyDenied("recursive permission change on / is forbidden")
    if re.search(r"/etc/sudoers|/etc/shadow|/etc/passwd\b", command):
        raise PolicyDenied("modifying authentication/sudo files is forbidden")
    if re.search(r"/var/log/agent|/opt/agent", command):
        raise PolicyDenied("modifying the agent's own files/journal is forbidden")

    # protected paths
    for pat in PROTECTED_PATH_PATTERNS:
        if re.search(pat, command):
            if context == "plan":
                # read references in a plan command could be harmless, but any command that
                # merely mentions these paths is rejected to keep the rule simple.
                raise PolicyDenied(f"plan touches protected path ({pat})")

    # interpreters and shell injection
    if FORBIDDEN_INTERPRETER_FLAGS.search(command):
        raise PolicyDenied("interpreter one-liners are forbidden in server commands")
    if re.search(r"\|\s*(sudo\s+)?(sh|bash|dash|zsh|ksh|python[0-9.]*|perl|ruby|php|node)\b", low):
        raise PolicyDenied("piping into an interpreter is forbidden")
    if re.search(r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(sh|bash|dash|zsh|python[0-9.]*|perl)\b", low):
        raise PolicyDenied("downloading and piping into shell is forbidden")
    if re.search(r"\beval\b", low) and context == "plan":
        raise PolicyDenied("eval is forbidden")
    if re.search(r"\bcrontab\s+[^\n]*-r\b", low):
        raise PolicyDenied("removing crontab is forbidden")

    # system account destructive ops
    if re.search(r"\b(userdel|deluser|groupdel|delgroup|passwd|chpasswd|visudo)\b", low):
        raise PolicyDenied("modifying system accounts is forbidden")

    # rm protections
    for seg in _segments(tokens):
        try:
            _, rest = _strip_sudo(seg)
        except PolicyDenied:
            rest = seg
        if not rest:
            continue
        base = rest[0].rsplit("/", 1)[-1]
        if base in ("xargs", "busybox", "env"):
            raise PolicyDenied(f"'{base}' is forbidden in plan steps")
        if base == "find" and any(a in ("-exec", "-execdir", "-ok", "-okdir", "-delete") or a.startswith(("-exec", "-ok")) for a in rest[1:]):
            raise PolicyDenied("find with -exec/-delete is forbidden in plan steps")
        if base == "rm":
            args = rest[1:]
            flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
            recursive = "r" in flags or "R" in flags or "--recursive" in args
            targets = [a for a in args if not a.startswith("-")]
            if not targets:
                raise PolicyDenied("rm without target")
            for t in targets:
                norm = t.rstrip("/") or "/"
                if norm in ("/", "/*", "~", "$HOME", ".", ".."):
                    raise PolicyDenied("rm of root/home/current directory is forbidden")
                if recursive and re.match(r"^/(etc|var|usr|bin|sbin|lib|lib64|boot|home|root|opt|srv|proc|sys|dev)(/|$)", norm):
                    raise PolicyDenied(f"recursive rm of system path {t} is forbidden")
                if recursive and "*" in t:
                    raise PolicyDenied("recursive rm with wildcard is forbidden")
    # SQL catastrophic statements. Analyse SQL payloads passed through psql -c as well
    # as the tokenized command text.
    payloads = []
    psql_sqls = detect_psql_sql(command)
    if psql_sqls:
        payloads.extend(psql_sqls)
    else:
        payloads.append(" ".join(a for a in tokens if not a in (">", ">>", "|")))
    for payload in payloads:
        sql_clean = _strip_sql_literals(payload)
        if re.search(r"(?i)\bDROP\s+(DATABASE|SCHEMA|TABLE|OWNED|USER|ROLE)\b", sql_clean) or \
           re.search(r"(?i)\bTRUNCATE\b", sql_clean) or \
           re.search(r"(?i)\bpg_dropcluster\b", sql_clean) or \
           re.search(r"(?i)\bdropdb\b", sql_clean):
            raise PolicyDenied("destructive SQL/DDL (DROP/TRUNCATE) is forbidden even in a plan")
        if re.search(r"(?i)\bALTER\s+SYSTEM\b", sql_clean):
            raise PolicyDenied("ALTER SYSTEM is forbidden")
        for stmt in re.split(r"(?i);", sql_clean):
            if re.search(r"(?i)\bDELETE\s+FROM\b", stmt) and not re.search(r"(?i)\bWHERE\b", stmt):
                raise PolicyDenied("DELETE without WHERE is forbidden")
            if re.search(r"(?i)\bUPDATE\s+\S+", stmt) and re.search(r"(?i)\bSET\b", stmt) and \
               not re.search(r"(?i)\bWHERE\b", stmt):
                raise PolicyDenied("UPDATE without WHERE is forbidden")
            if re.search(r"(?i)\bDELETE\b", stmt) and not re.search(r"(?i)\bDELETE\s+FROM\b", stmt):
                raise PolicyDenied("unsupported DELETE syntax")


def _segments(tokens):
    segs, cur = [], []
    for t in tokens:
        if t in ("|", ";", "&&", "||"):
            segs.append(cur); cur = []
        else:
            cur.append(t)
    segs.append(cur)
    return segs


def validate_plan_step(command: str):
    """Validate one mutating command that will be part of a human-approved plan."""
    if not isinstance(command, str) or not command.strip():
        raise PolicyDenied("empty plan step command")
    if "\n" in command or "\r" in command:
        raise PolicyDenied("multi-line commands are not allowed in plan steps")
    tokens = _tokenize(command)
    for t in tokens:
        if t in (";", "&&", "||", "&", "|&", "|", "(", ")", "{", "}", "\n"):
            raise PolicyDenied(f"shell control operator not allowed in plan step: {t}")
        if t in (">", ">>"):
            # allow simple redirect but validate destination below
            continue
        if t == "<":
            raise PolicyDenied("input redirection is not allowed in plan step")
    if "$(" in command or "`" in command or "${" in command:
        raise PolicyDenied("command substitution is not allowed in plan step")
    _denylist(command, tokens, "plan")
    # first command binary checks
    for seg in _segments(tokens):
        try:
            _, rest = _strip_sudo(seg)
        except PolicyDenied as e:
            if "sudo -l" in command:
                continue
            raise e
        if not rest:
            continue
        # redirect-only or assignment? reject assignments
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rest[0]):
            raise PolicyDenied("environment assignment is not allowed in plan step")
        # skip redirection tokens inside segment for binary lookup
        idx = 0
        while idx < len(rest) and rest[idx] in (">", ">>"):
            idx += 1
        if idx >= len(rest):
            raise PolicyDenied("plan step has no command")
        cmd = rest[idx].rsplit("/", 1)[-1]
        if cmd in FORBIDDEN_BINARIES_MUTATION:
            raise PolicyDenied(f"interpreter/shell '{cmd}' is forbidden in plan steps")
        if cmd == "python" or re.match(r"^python[0-9.]+$", cmd):
            # allow script invocation only without -c and with a file path
            if any(a == "-c" or a.startswith("-c") for a in rest[idx + 1:]):
                raise PolicyDenied("python -c is forbidden in plan steps")
        if re.search(r"(?i)^(sh|bash|dash|zsh)$", cmd):
            raise PolicyDenied("shell invocation is forbidden in plan steps")
    # validate redirect targets are not protected
    for i, t in enumerate(tokens):
        if t in (">", ">>") and i + 1 < len(tokens):
            target = tokens[i + 1]
            for pat in PROTECTED_PATH_PATTERNS:
                if re.search(pat, target):
                    raise PolicyDenied("redirect to protected path is forbidden")
    return True


def validate_precondition(pre: dict):
    if not isinstance(pre, dict):
        raise PolicyDenied("precondition must be an object")
    cmd = pre.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        raise PolicyDenied("precondition requires command")
    check_read_command(cmd)
    has_expectation = (
        isinstance(pre.get("expect_contains"), str) or
        isinstance(pre.get("expect_not_contains"), str) or
        isinstance(pre.get("expect_exit_code"), int)
    )
    if not has_expectation:
        raise PolicyDenied("precondition requires expect_contains, expect_not_contains or expect_exit_code")
    return True


def validate_plan(plan: dict):
    """Validate plan structure, data impact and every step. Raises PolicyDenied."""
    if not isinstance(plan, dict):
        raise PolicyDenied("plan must be an object")
    steps = plan.get("steps")
    if not isinstance(steps, list):
        raise PolicyDenied("plan.steps must be a list")
    if not isinstance(plan.get("summary"), str) or not plan["summary"].strip():
        raise PolicyDenied("plan.summary is required")
    if not isinstance(plan.get("risks"), str) or not plan["risks"].strip():
        raise PolicyDenied("plan.risks is required")
    preconditions = plan.get("preconditions")
    if steps and (not isinstance(preconditions, list) or len(preconditions) == 0):
        raise PolicyDenied("mutating plan requires at least one read-only precondition")
    if preconditions is None:
        preconditions = []
    if not isinstance(preconditions, list):
        raise PolicyDenied("plan.preconditions must be a list")
    for pre in preconditions:
        validate_precondition(pre)

    detected_data = False
    declared_data = False
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise PolicyDenied(f"step {i} must be an object")
        cmd = step.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise PolicyDenied(f"step {i} requires command")
        if not isinstance(step.get("description"), str) or not step["description"].strip():
            raise PolicyDenied(f"step {i} requires description")
        validate_plan_step(cmd)
        if step.get("data_change") is True:
            declared_data = True
        if is_data_change_command(cmd):
            detected_data = True
        if not isinstance(step.get("rollback"), str) or not step["rollback"].strip():
            raise PolicyDenied(f"step {i} requires rollback description")
        if not isinstance(step.get("risk"), str) or not step["risk"].strip():
            raise PolicyDenied(f"step {i} requires risk description")

    if detected_data or declared_data:
        di = plan.get("data_impact")
        if not isinstance(di, dict):
            raise PolicyDenied("data-mutating plan requires data_impact with rows_affected, samples and rollback")
        if not isinstance(di.get("rows_affected"), int) or di["rows_affected"] <= 0:
            raise PolicyDenied("data_impact.rows_affected must be a positive integer")
        if not isinstance(di.get("samples"), list) or len(di["samples"]) == 0:
            raise PolicyDenied("data_impact.samples must contain examples of affected records")
        if not isinstance(di.get("rollback"), str) or not di["rollback"].strip():
            raise PolicyDenied("data_impact.rollback is required")
    return True
