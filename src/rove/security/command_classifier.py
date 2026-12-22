import re
import shlex
from pathlib import Path


MULTI_SUBCOMMAND_TOOLS = {
    "git",
    "npm",
    "cargo",
    "docker",
    "docker-compose",
    "yarn",
    "pnpm",
    "kubectl",
    "gh",
    "ruff",
}


def extract_command_prefix(command: str) -> str:
    """Extract a command prefix for session authorization.

    For multi-subcommand CLI tools (git, npm, cargo, docker, etc.),
    it extracts the binary and the primary subcommand (e.g. 'git commit', 'npm test').
    For python -m, it extracts 'python -m <module>' (e.g. 'python -m pytest').
    For single-level tools (pytest, ruff, make, etc.), it extracts the binary name.
    If prefixed with 'cd <dir> &&', it preserves the cd prefix and extracts the actual command.
    """
    cmd = command.strip()
    if not cmd:
        return ""

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()

    if not tokens:
        return ""

    prefix_parts: list[str] = []
    idx = 0

    # Handle 'cd <dir> &&' or 'cd <dir> ;' prefix
    if len(tokens) >= 3 and tokens[0] == "cd" and tokens[2] in {"&&", ";"}:
        prefix_parts.extend(["cd", f'"{tokens[1]}"', tokens[2]])
        idx = 3

    if idx >= len(tokens):
        return tokens[0]

    sub_tokens = tokens[idx:]
    first = Path(sub_tokens[0]).name

    if first == "python" and len(sub_tokens) >= 3 and sub_tokens[1] == "-m":
        prefix_parts.append(f"python -m {sub_tokens[2]}")
    elif first in MULTI_SUBCOMMAND_TOOLS and len(sub_tokens) >= 2:
        s_idx = 1
        subcmd = first
        while s_idx < len(sub_tokens):
            t = sub_tokens[s_idx]
            if t in {"-C", "-c"}:
                s_idx += 2
                continue
            if t.startswith("-"):
                s_idx += 1
                continue
            subcmd = f"{first} {t}"
            break
        prefix_parts.append(subcmd)
    else:
        prefix_parts.append(first)

    return " ".join(prefix_parts)


# One shell token at a time: blanks, harmless redirections, file redirections, words, operators
_QUOTED = r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\""""
_TOKEN = re.compile(rf"""
    (?P<blank>[ \t]+)
  | (?P<discard>(?:(?:[012]?(?:>>?|>\||>&)|&>>?)[ \t]*/dev/(?:null|zero)|[012]?>&[ \t]*[12])(?=[ \t;|&]|$))
  | (?P<redirect>(?:[012]?(?:>>?|>\|)|&>>?)[ \t]*(?P<target>(?:{_QUOTED}|[^\s\\'"();<>|&])+))
  | (?P<word>(?:{_QUOTED}|[^\s\\'"();<>|&])+)
  | (?P<op>[();<>|&]+)
""", re.X)
_GLOB = re.compile(rf"""((?:{_QUOTED}|[^\\'"*?\[])*)[*?\[]""")

# Variables that change which code runs, which config is read or where files are written
_UNSAFE_ENV = re.compile(r"GIT_|LD_|DYLD_|Malloc|BASH|POSIX|(?:.*(?:PATH|HOME|PAGER)|ENV|TMPDIR)=")


def _sed_body(delim: str) -> str:
    # GNU ends a regex at a delimiter inside [...], BSD does not, so brackets may not contain one
    return rf"(?:(?!{delim})[^\\\[]|\\.|\[(?!\^?\])\^?(?:\[:[a-z]+:\]|\\[a-z]|(?!{delim})[^\]\[\\])+\])*"


# Printing-only sed scripts: no w/W (write), e (execute), r/R (read another file)
_SED_ADDR = rf"(?:\d+(?:~\d+)?|/{_sed_body('/')}/I?)"
_SED_RANGE = rf"(?:{_SED_ADDR}(?:,[ ]*(?:{_SED_ADDR}|[+~]\d+))?)?[ ]*!?[ ]*"


def _sed_command(d: str) -> str:
    # d names the group holding the delimiter of s/// and y///
    return (
        rf"(?:{_SED_RANGE}\{{[ ;]*)*{_SED_RANGE}(?:[pPdDhHgGxnNlF=]|[qQ]\d*|"
        rf"[sy](?P<{d}>[/|#,@:!%_]){_sed_body(f'(?P={d})')}(?P={d})(?:(?!(?P={d}))[^\\]|\\.)*(?P={d})[gpiImM0-9]*)"
    )


_SED_SCRIPT = re.compile(rf"[ ]*{_sed_command('d1')}(?:[ ;}}]+{_sed_command('d2')})*[ ;}}]*")

_GIT_LOG_FLAGS = (
    r"--|-\d+|-[abceghimnpqrstuwzBCDEFGLMPRSUWX].*|--(?:"
    r"abbrev|abbrev-commit|after|all|all-match|ancestry-path|author|author-date-order|before|binary|boundary|"
    r"branches|cached|cc|check|cherry|cherry-mark|cherry-pick|color|color-moved|color-words|committer|"
    r"compact-summary|cumulative|date|date-order|decorate|decorate-refs|diff-algorithm|diff-filter|dirstat|"
    r"dst-prefix|email|exit-code|extended-regexp|find-copies|find-copies-harder|find-renames|first-parent|"
    r"fixed-strings|follow|format|full-history|full-index|function-context|graph|grep|group|histogram|"
    r"ignore-all-space|ignore-blank-lines|ignore-cr-at-eol|ignore-space-at-eol|ignore-space-change|"
    r"ignore-submodules|include-untracked|inter-hunk-context|invert-grep|left-right|max-count|max-parents|"
    r"merge-base|merges|min-parents|minimal|name-only|name-status|no-abbrev-commit|no-color|no-decorate|"
    r"no-ext-diff|no-index|no-merges|no-notes|no-patch|no-prefix|no-relative|no-renames|no-textconv|no-walk|"
    r"not|notes|numbered|numstat|oneline|only-untracked|parents|patch|patch-with-stat|patience|perl-regexp|"
    r"pickaxe-all|pickaxe-regex|pretty|quiet|raw|regexp-ignore-case|relative|relative-date|remotes|reverse|"
    r"shortstat|show-pulls|simplify-by-decoration|since|skip|source|src-prefix|staged|stat|submodule|summary|"
    r"tags|text|topo-order|unified|until|walk-reflogs|word-diff|word-diff-regex)(?:=.*)?"
)
_GIT_REF_FLAGS = (
    r"contains|no-contains|merged|no-merged|points-at|list|sort|format|column|no-column|color|no-color|"
    r"ignore-case|omit-empty"
)


class CommandClassifier:
    """Classifies shell commands to identify safe read-only operations.

    Safe read-only commands:
    1. Only use tools from a verified read-only whitelist (cat, ls, grep, git status, etc.).
    2. Contain no output redirections (>, >>, etc.) and no writing tools (tee, etc.).
    3. Allow pipelines and chaining only if ALL stages are verified safe read-only.
    4. Do not contain command substitutions ($(cmd), `cmd`) or suspicious expansions.
    5. Do not access sensitive files (.env, private keys, credentials).
    6. Do not escape the workspace directory.
    7. Commands that can write files or run programs only accept allowlisted flags;
       unknown flags are unsafe (GNU tools also accept abbreviations such as --outp=x).
    """

    SAFE_READ_COMMANDS = {
        "cat",
        "ls",
        "head",
        "tail",
        "wc",
        "grep",
        "egrep",
        "fgrep",
        "find",
        "pwd",
        "which",
        "whereis",
        "file",
        "stat",
        "tree",
        "echo",
        "printf",
        "diff",
        "uniq",
        "sort",
        "cut",
        "strings",
        "column",
        "col",
        "true",
        "false",
        "cd",
        "sed",
    }

    # Read-only flags of whitelisted commands that also have writing or executing ones
    SAFE_FLAGS = {
        "sed": r"-[nErsuz]*(?:e.*)?|--(?:quiet|silent|regexp-extended|separate|unbuffered|null-data|posix|sandbox|expression=.*)",
        "sort": r"-[bcCdfghiMmnRrsuVz]*(?:[ktS].*)?|--(?:check|debug|dictionary-order|field-separator|general-numeric-sort|"
                r"human-numeric-sort|ignore-case|ignore-leading-blanks|key|merge|month-sort|numeric-sort|parallel|"
                r"random-sort|reverse|sort|stable|unique|version-sort|zero-terminated)(?:=.*)?",
        "uniq": r"-[cdDiuz]*(?:[fsw]\d*)?|--(?:count|repeated|all-repeated|unique|ignore-case|zero-terminated|"
                r"skip-fields=\d+|skip-chars=\d+|check-chars=\d+)",
        # tree reads flag values from the next argument, so every letter in a cluster counts
        "tree": r"-[aACcDdFfghIiJLlNnPpQqrSstUuvXx\d]+|--(?:charset|device|dirsfirst|du|filelimit|filesfirst|gitignore|"
                r"ignore-case|inodes|matchdirs|metafirst|noreport|prune|si|sort|timefmt)(?:=.*)?",
        "file": r"-[bEhIikLNr0]+|--(?:brief|dereference|extension|keep-going|mime|mime-encoding|mime-type|"
                r"no-dereference|print0|raw)",
        "printf": r"-(?!v).*",  # bash: printf -v PATH ... changes later lookups
    }

    GIT_SAFE_FLAGS = {
        "status": r"--|-[bsvz]*(?:u\w*)?|--(?:short|branch|porcelain|long|verbose|untracked-files|ignored|"
                  r"ignore-submodules|show-stash|ahead-behind|no-ahead-behind|renames|no-renames|column)(?:=.*)?",
        "diff": _GIT_LOG_FLAGS,
        "log": _GIT_LOG_FLAGS,
        "show": _GIT_LOG_FLAGS,
        "shortlog": _GIT_LOG_FLAGS,
        "stash": _GIT_LOG_FLAGS,
        "branch": rf"-[ailrv]+|--(?:all|remotes|verbose|show-current|abbrev|no-abbrev|{_GIT_REF_FLAGS})(?:=.*)?",
        "tag": rf"-[il]*(?:n\d*)?|--(?:{_GIT_REF_FLAGS})(?:=.*)?",
        "remote": r"-v|--(?:verbose|all|push)",
        "cat-file": r"-[tsep]|--(?:batch|batch-check|batch-all-objects|batch-command|buffer|unordered|follow-symlinks)(?:=.*)?",
        "rev-parse": r"-.*",
        "describe": r"-.*",
        "ls-files": r"-.*",
    }
    GIT_GLOBAL_FLAGS = {"--no-pager", "-P", "--no-optional-locks", "--literal-pathspecs", "--version"}
    GIT_LIST_FLAGS = {"--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}

    DANGEROUS_FIND_FLAGS = {
        "-delete",
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
    }

    SENSITIVE_KEYWORDS = {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "authorized_keys",
        "credentials",
    }

    SENSITIVE_EXTENSIONS = {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
    }

    ALLOWED_SYSTEM_PATHS = {
        "/dev/null",
        "/dev/stdin",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/zero",
    }

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace.resolve()

    def classify(self, command: str) -> tuple[bool, str]:
        """Classifies a command as safe read-only or requiring approval.

        Returns:
            (is_safe, reason)
        """
        is_safe, reason, _, targets = self._analyze(command)
        if is_safe and targets:
            return False, f"Output redirection to {targets[0]} writes a file"
        return is_safe, reason

    def _analyze(self, command: str) -> tuple[bool, str, list[list[str]], list[str]]:
        """Classify a command apart from its file redirections, which are returned as raw targets."""
        if not isinstance(command, str) or not command.strip():
            return False, "Empty or non-string command", [], []

        cmd = command.strip()

        # Check for command substitution and dynamic expansions
        if "$(" in cmd:
            return False, "Command substitution ($(...)) detected", [], []
        if "`" in cmd:
            return False, "Command substitution (backticks) detected", [], []
        if "${" in cmd:
            return False, "Shell parameter expansion (${...}) detected", [], []

        # Bare $VAR (e.g. $HOME) also expands at runtime and its value is
        # unknowable statically, so it bypasses every path/sensitive check below
        if "$" in cmd:
            return False, "Shell variable expansion ($VAR) is not allowed in read-only commands", [], []

        # shlex treats raw newlines as whitespace, so everything after a newline
        # would be merged into the first sub-command and bypass chain-splitting
        if "\n" in cmd or "\r" in cmd:
            return False, "Multi-line commands are not auto-approved (newline may hide extra commands)", [], []

        sub_commands, targets, reason = self._split_sub_commands(cmd)
        if reason:
            return False, reason, [], []

        # Validate each sub-command
        for sub_cmd in sub_commands:
            is_sub_safe, reason = self._validate_sub_command(sub_cmd)
            if not is_sub_safe:
                return False, reason, [], []

        return True, "Safe read-only command", sub_commands, targets

    @staticmethod
    def _split_sub_commands(cmd: str) -> tuple[list[list[str]], list[str], str]:
        """Split into sub-commands and redirect targets, both still quoted; a non-empty reason means unsafe."""
        sub_commands: list[list[str]] = [[]]
        targets: list[str] = []
        pos = 0
        while pos < len(cmd):
            m = _TOKEN.match(cmd, pos)
            if m is None:
                return [], [], f"Failed to tokenize command at {cmd[pos:pos + 20]!r}"
            pos, token = m.end(), m[0]
            if m.lastgroup == "word":
                if token.startswith("#"):
                    return [], [], "Shell comment detected"
                # '3>' and '{fd}>' are file descriptors, not arguments
                if cmd[pos:pos + 1] in {"<", ">"} and re.fullmatch(r"\d+|\{\w+\}", token):
                    return [], [], f"Redirection of file descriptor {token!r} detected"
                sub_commands[-1].append(token)
            elif m.lastgroup == "redirect":
                targets.append(m["target"])
            elif m.lastgroup == "op":
                if "<" in token or ">" in token:
                    return [], [], f"Redirection operator {token!r} detected"
                if token not in {"|", "&&", "||", ";", "&"}:
                    return [], [], f"Shell operator {token!r} is not allowed in read-only commands"
                # 残缺命令（'| cat'、'cat a &&'）无法静态判定，一律拒绝
                if not sub_commands[-1]:
                    return [], [], "Empty sub-command around chain operator"
                sub_commands.append([])
        if not sub_commands[-1]:
            return [], [], "Trailing chain operator with no command"
        return sub_commands, targets, ""

    def find_workspace_escape(self, command: str) -> str | None:
        """返回第一个逃出工作区的路径参数，没有则返回 None；无法分词时返回占位串以触发拒绝。"""
        if not isinstance(command, str) or not command.strip():
            return None

        try:
            lexer = shlex.shlex(command.strip(), punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return "<unparsable command>"

        for token in tokens:
            if token.startswith("-"):
                continue
            clean = token.strip("\"'")
            if not clean:
                continue
            is_within, _ = self._check_path_bounds(clean)
            if not is_within:
                return token
        return None

    def is_workspace_redirection(self, command: str) -> bool:
        """只读命令把输出重定向到工作区内的普通文件时返回 True（WORKSPACE 模式用）。"""
        is_safe, _, sub_commands, targets = self._analyze(command)
        if not is_safe or not targets:
            return False
        # 重定向目标相对 cd 之后的目录，这里按工作区根目录解析，遇到 cd 就无法判定
        if any(shlex.split(word)[0] == "cd" for sub_cmd in sub_commands for word in sub_cmd):
            return False
        return all(self._is_writable_target(target) for target in targets)

    def _is_writable_target(self, raw: str) -> bool:
        target = shlex.split(raw)[0]
        if target in self.ALLOWED_SYSTEM_PATHS:
            return True
        # 通配符、花括号和 ~ 由 shell 展开，# 开头是注释
        if not target or raw[0] in "~#" or re.search(r"[*?\[{]", re.sub(_QUOTED, "", raw)):
            return False
        return not self.is_protected_path(target)

    def is_protected_path(self, raw: str) -> bool:
        """路径逃出工作区，或（跟随符号链接后）是 git 元数据、.env、密钥文件时返回 True。"""
        try:
            path = self._workspace / raw
            resolved = path.resolve()  # 悬空链接也会解析到目标
        except (OSError, RuntimeError, ValueError):
            return True
        if not resolved.is_relative_to(self._workspace):
            return True
        for p in (path, resolved):
            rel = p.relative_to(self._workspace) if p.is_relative_to(self._workspace) else p
            # git 会执行 config 里的程序，并把任何含 HEAD 文件的目录当成（裸）仓库
            if ".git" in (part.lower() for part in rel.parts) or rel.name.lower() == "head":
                return True
            if self._check_sensitive_token(str(rel))[0]:
                return True
        parents = (p for p in resolved.parents if p.is_relative_to(self._workspace))
        return any((p / "HEAD").is_file() or (p / "HEAD").is_symlink() for p in parents)

    def _validate_sub_command(self, words: list[str]) -> tuple[bool, str]:
        # Skip leading environment variable assignments: VAR=val
        idx = 0
        while idx < len(words) and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", words[idx]):
            if _UNSAFE_ENV.match(words[idx]):
                return False, f"Environment assignment {words[idx]!r} can change what gets executed"
            idx += 1

        if idx >= len(words):
            return False, "Sub-command only contains environment assignments"

        # From here on compare what the program really receives, with quotes removed
        prog, *args = [shlex.split(w)[0] for w in words[idx:]]
        words = words[idx + 1:]

        if prog != "git" and prog not in self.SAFE_READ_COMMANDS:
            return False, f"Command {prog!r} is not in safe read-only whitelist"

        for word in words:
            bare = re.sub(_QUOTED, "", word)
            braces = bare[bare.find("{"):bare.rfind("}")] if "{" in bare and "}" in bare else ""
            if "," in braces or ".." in braces:
                return False, f"Brace expansion {word!r} detected"
            # '*' may expand to a file named like a flag
            glob = _GLOB.match(word)
            if glob and (prog in self.SAFE_FLAGS or prog in {"git", "find"}):
                if "".join(shlex.split(glob[1]))[:1] in {"", "-"}:
                    return False, f"Glob {word!r} may expand to a flag"

        if prog in self.SAFE_FLAGS:
            for arg in args:
                if arg.startswith("-") and arg != "-" and not re.fullmatch(self.SAFE_FLAGS[prog], arg):
                    return False, f"{prog} flag {arg!r} is not a known read-only flag"

        reason = ""
        if prog == "git":
            reason = self._check_git(args)
        elif prog == "find":
            bad = next((a for a in args if a in self.DANGEROUS_FIND_FLAGS), None)
            reason = f"find flag {bad!r} can execute commands or modify files" if bad else ""
        elif prog == "sed":
            reason = self._check_sed(args, words)
        elif prog == "uniq":
            reason = self._check_uniq(args, words)
        if reason:
            return False, reason

        # Check all tokens in sub-command for sensitive files and workspace escape
        for arg in args:
            if not arg:
                continue

            # Sensitive file check
            is_sensitive, sensitive_reason = self._check_sensitive_token(arg)
            if is_sensitive:
                return False, sensitive_reason

            # Workspace boundary check (if argument looks like a path)
            if not arg.startswith("-"):
                is_within, path_reason = self._check_path_bounds(arg)
                if not is_within:
                    return False, path_reason

        return True, "Sub-command is safe read-only"

    @staticmethod
    def _check_sed(args: list[str], words: list[str]) -> str:
        has_script = next_is_script = False
        for arg, word in zip(args, words):
            script = None
            if next_is_script:
                script, next_is_script = arg, False
            elif m := re.fullmatch(r"(?:-[nErsuz]*e|--expression=)(.*)", arg):
                has_script = True
                if m[1] or arg.startswith("--"):
                    script = m[1]
                else:
                    next_is_script = True
            elif not has_script and (arg == "-" or not arg.startswith("-")):
                # BSD sed stops parsing flags here, so this is the script even if -e follows
                script, has_script = arg, True
            if script is not None and (_GLOB.match(word) or not _SED_SCRIPT.fullmatch(script)):
                return f"sed script {script!r} is not a known print-only script"
        return ""

    @staticmethod
    def _check_uniq(args: list[str], words: list[str]) -> str:
        # uniq's second operand is an output file
        operands = 0
        next_is_value = False
        for arg, word in zip(args, words):
            if next_is_value:
                next_is_value = False
            elif arg.startswith("-") and arg != "-":
                if operands:
                    return "uniq flag after the input file may be read as an output file"
                next_is_value = arg[-1] in "fsw" and not arg.startswith("--")
            else:
                operands += 1
            if operands > 1 or _GLOB.match(word):
                return "uniq writes to its second file argument"
        return ""

    def _check_git(self, args: list[str]) -> str:
        # -c, --exec-path, --git-dir and other global flags can make git run arbitrary programs
        while args and args[0].startswith("-"):
            if args[0] != "-C" and args[0] not in self.GIT_GLOBAL_FLAGS:
                return f"git global flag {args[0]!r} is not a known read-only flag"
            args = args[2 if args[0] == "-C" else 1:]
        if not args:
            return ""

        subcmd, *args = args
        if subcmd not in self.GIT_SAFE_FLAGS:
            return f"git subcommand {subcmd!r} is not in safe read-only whitelist"
        for arg in args:
            if arg.startswith("-") and not re.fullmatch(self.GIT_SAFE_FLAGS[subcmd], arg):
                return f"git {subcmd} flag {arg!r} is not a known read-only flag"

        operands = [a for a in args if not a.startswith("-")]
        if subcmd in {"branch", "tag"} and operands:
            # A name creates a ref unless list mode is on. The list flag must come first:
            # in 'git branch --format --list x' it is only the value of --format
            first = next(a for a in args if not re.fullmatch(r"-\w+", a)).split("=")[0]
            if first not in self.GIT_LIST_FLAGS and not (subcmd == "tag" and args[0].startswith("-l")):
                return f"git {subcmd} argument {operands[0]!r} might create a {subcmd}"
        elif subcmd == "stash" and (not args or args[0] not in {"list", "show"}):
            return "git stash without 'list' or 'show' modifies working directory"
        elif subcmd == "remote" and operands and operands[0] != "get-url":
            return f"git remote operation {operands[0]!r} may modify configuration or contact the remote"
        return ""

    def _check_sensitive_token(self, token: str) -> tuple[bool, str]:
        t_lower = token.lower()
        t_path = Path(token)
        file_name = t_path.name.lower()

        # .env or .env.local etc.
        if file_name == ".env" or file_name.startswith(".env."):
            return True, f"Access to environment configuration file {token!r} requires approval"

        # Specific sensitive keywords
        for keyword in self.SENSITIVE_KEYWORDS:
            if keyword in file_name or keyword in t_lower:
                return True, f"Access to sensitive credential or key file {token!r} requires approval"

        # Sensitive extensions
        if t_path.suffix.lower() in self.SENSITIVE_EXTENSIONS:
            return True, f"Access to key or certificate file {token!r} requires approval"

        return False, ""

    def _check_path_bounds(self, token: str) -> tuple[bool, str]:
        # Whitelist standard virtual system devices
        if token in self.ALLOWED_SYSTEM_PATHS:
            return True, ""

        # Only evaluate paths that appear to be filesystem paths
        # (e.g. starts with /, ~, or contains .. or path separator)
        if token.startswith(("/", "~")) or ".." in token:
            try:
                expanded = Path(token).expanduser()
                if expanded.is_absolute():
                    resolved = expanded.resolve()
                else:
                    resolved = (self._workspace / expanded).resolve()

                if not resolved.is_relative_to(self._workspace):
                    return False, f"Path {token!r} escapes workspace root"
            except (ValueError, RuntimeError):
                return False, f"Could not resolve path {token!r}"

        return True, ""
