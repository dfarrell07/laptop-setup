#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stop Bash commands that would make Claude Code ask a person.

It denies three shapes, each with the rewrite to use, so the agent retries instead of someone being asked.

Claude Code's built-in removal check parses every Bash command, heredoc bodies included, and asks a person when it
cannot be sure it read the command the way the shell will. Bypass mode and permission rules cannot answer that ask.
Literal data in a quoted heredoc trips it (make's `$$(`, for one), so writing a Makefile or script with
`cat > file <<'EOF'` can stall an unattended agent on a prompt. The Write tool takes the same content with no shell
parsing, so this hook denies `cat`/`tee` heredocs that write a local file and says to use Write instead. It only ever
denies: heredocs that feed a program (git commit -F -, python3 -, ssh host sh -s, kubectl apply -f -), `sudo tee`,
and heredoc bodies, quoted text or comments that merely mention such a command pass untouched.

The second shape is a path with a glob before `..` (`a/*/../b`). The shell expands it before the file is opened, so
Claude Code cannot check it against the read deny rules and asks, even for a read-only command in bypass mode
(reproduced on 2.1.340).

The third is make's `$$(` or `$${` anywhere in the command, whatever runs it. The removal check misreads either one in a
heredoc that feeds a program (`python3 - <<'EOF'`), a here-string, `python3 -c '...'` or a `printf` format, and asks
(reproduced on 2.1.333 to 2.1.345; with a heredoc, only when quoted text follows it). A background subagent waited 87
minutes on one. To a shell, `$$` is the process ID, so `$$(` and `$${` are almost never meant there: the rewrite is a
scratchpad file written with the Write tool and run, or the Grep tool to search for them. A plain `$(`, `${` or `$$VAR`
passes.

The fourth shape is a command whose own side effect is an operating-system prompt nobody is there to answer (docs/
prompt-free-agents.md): `sfltool` (macOS asks for an administrator password), `osascript` that scripts another application
(macOS asks whether Terminal may control this Mac; granting it is never right), and `rm` or `sh -c '... rm ...'` with a
run-time (`$`) target, which Claude Code's removal check cannot verify. Each denial names the command to use instead.

Three more shapes came out of the 2026-12-25 prompt audit, where each made the removal check ask and sat 120 s: zsh
parameter-expansion flags (`${(z)x}`, `${(k)m}`, `${(s:,:)x}`) anywhere in the command, `rmdir .` (or `..`, `./.`,
`../..`), and `rm` or `rmdir` of `/` or of `/` plus one path component (`/tmp`, `//`, `/tmp/..`, `/nonexistent-guard`),
judged after the path is normalised.
"""
import json
import os
import posixpath
import re
import shlex
import sys

# <<EOF, <<-'EOF', <<"END-PY", <<\EOF, <<E"OF", <<$'EOF'; not the <<< of a here-string. The whole word is the delimiter
# once its quoting is removed, the \r of a CRLF line included, so a CRLF command's body ends at EOF\r.
WORD_PART = r'\$\'(?:[^\'\\]|\\.)*\'|\'[^\']*\'|"(?:[^"\\]|\\.)*"|\\.|[^ \t\n;&|<>()\'"\\]'
HEREDOC = re.compile(rf'(?<!<)<<(?!<)(-?)[ \t]*((?:{WORD_PART})+)')
DOUBLE_QUOTED = re.compile(r'(?:[^"\\]|\\.)*')  # the rest of a double-quoted string, from just inside its opening quote
SEGMENT = re.compile(r'&&|\|\||;|\|&|(?<!>)\|')  # not the | of >|
ENV = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=\S*$')
BACKGROUND = re.compile(r'(?<![<>&|])&(?![>&])')  # a lone &, not that of &&, |&, 2>&1, <&3 or &>
PREFIX = {'!', 'then', 'do', 'else', 'command', 'time', 'exec', 'env'}
WRAPPERS = PREFIX | {'if', 'elif', 'while', 'until', 'nohup', 'setsid', 'nice', 'ionice', 'stdbuf', 'timeout', 'gtimeout'}
WRAPPER_ARG = {'-a', '-c', '-k', '-n', '-s', '-u'}  # their options that take a separate value (nice -n 5, env -u X)
REDIRECT_OP = re.compile(r'(?:1|&)?>>?\|?$')
# stdout (bare, 1>, &> or >&) to a target; 2>, >&N and >(process substitution) are not file writes of the heredoc text
REDIRECT = re.compile(r'(?:^|(?<=[\s;&|(]))(?:1|&)?>>?\|?(&?)\s*([^\s&|;<>()][^\s&|;<>]*)')
FD_REDIRECT = re.compile(r'^\d*[<>]')  # 2>/dev/null, 2>&1 and the like, as tee arguments
NOT_A_FILE = re.compile(r'^/dev/(?:null|stdout|stderr|fd/\d+|tty)$')
REASON = ('Write this file with the Write tool, not a Bash heredoc; to append (>>, tee -a) to a file that exists, use the '
          'Edit tool, since Write replaces the whole file. Claude Code\'s removal check misreads some heredoc '
          'bodies (make\'s $$( for one) and then asks a person, even in bypass mode. Run the rest of the command '
          'separately once the file exists.')
MAKE_DOLLAR = re.compile(r'\$\$[({]')
MAKE_REASON = ('Keep make\'s $$( and $${ out of Bash commands: Claude Code\'s removal check misreads them in heredoc '
               'bodies and quoted text and asks a person, even in bypass mode. Write the program or text to a '
               'scratchpad file with the Write tool and run that file (python3 -I FILE, bash FILE); for a commit '
               'or PR message, pass the file (git commit -F FILE, gh ... --body-file FILE); to change a Makefile, '
               'use the Edit tool; to search for them, use the Grep tool.')
# zsh parameter-expansion flags: ${(z)x}, ${(k)m}, ${(f)t}, ${(s:,:)x}, ${(@f)"$(ls)"}. A flag group of any length (a
# separator may hold parentheses), then a character zsh reads as the start of the name: JS such as `${(a+b)}` or
# `${(x || 0).toFixed(2)}` in a template literal has none. Each branch of the loop starts with a different character,
# so a run of `${(` with no `)` is scanned once, not once per start.
ZSH_FLAG = re.compile(r'\$\{\((?:[^()\n]|\([^()\n]*\))+\)(?=[\w$"{@:#])|\$\{\([^)\n]{1,24}\)(?=[\w$"{@:#])')
ZSH_FLAG_REASON = ('Do not use zsh parameter-expansion flags such as ${(z)x}, ${(k)m}, ${(f)t} or ${(s:,:)x}: Claude Code '
                   'cannot be sure it read them the way the shell will and asks a person, even in bypass mode, so the '
                   'command waits and does not run. Split with `set -- $(...)` or `while read -r line`, or write the '
                   'logic as a python3 file with the Write tool and run that file; to write text that contains them, use '
                   'the Write tool, for a commit or PR message pass a file (git commit -F FILE, gh ... --body-file FILE), '
                   'and to search for them use the Grep tool.')
SFLTOOL_REASON = ('Do not run sfltool: macOS asks for an administrator password in a dialog nobody can answer. Read the '
                  'Background Items state with `plutil -p` on the launch agent plist or `launchctl print gui/$(id -u)`.')
OSASCRIPT = re.compile(r'system events|\btell\s+app(?:lication)?\b|\bapplication\s*\(|application\s+"', re.I)  # not JXA's currentApplication()
OSASCRIPT_REASON = ('Do not script another application with osascript: macOS asks whether Terminal may control this Mac, '
                    'and that grant is never given to agents. Use `aerospace list-windows` for windows, `launchctl print` '
                    'for launch agents, or a CGWindowList query; osascript for `display notification` alone is fine.')
# an rm in command position inside a script string (not `git rm`, `echo rm`), a run-time word within 300 characters
RM_RUNTIME = re.compile(r'(?:^|[;&|(\'"\n])[ \t]*(?:sudo[ \t]+(?:-\S+[ \t]+)*)?rm\s(?:[^;&|\n\\]|\\[\s\S]){0,300}?\$')
SHELL_C = {'sh', 'bash', 'zsh', 'dash'}
SUDO_ARG = {'-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U', '-r', '-t'}  # sudo options that take a value
RM_REASON = ('Give rm a literal absolute path as its own command, never a $VARIABLE, $(...) result or an sh -c string: '
             'Claude Code\'s removal check cannot verify a run-time target and asks a person, even in bypass mode. '
             'Resolve the path first, print it, then run rm with it typed out; scratch under ~/tmp/t is cleaned '
             'automatically after 7 days, so leaving it is also fine.')
RMDIR_CWD = re.compile(r'\.|(?:\.\./)*\.\.')  # the working directory or a parent, after normpath: ., .., ../..
RMDIR_CWD_REASON = ('Do not rmdir the working directory or its parent (rmdir . or ..): Claude Code\'s removal check cannot '
                    'verify it and asks a person, even in bypass mode. cd out of it and rmdir its literal absolute path '
                    'as its own command, or leave scratch under ~/tmp/t, which is cleaned automatically after 7 days.')
ROOT_LEVEL = re.compile(r'/(?:[^/]+/?)?')  # `/`, or `/` and one path component: /tmp, /home/, /*, /nonexistent-guard
ROOT_LEVEL_REASON = ('Do not rm or rmdir a root-level path (/, /tmp, /home, /nonexistent-guard): Claude Code\'s removal '
                     'check cannot verify it and asks a person, even in bypass mode, and it is never what you mean. '
                     'Name a literal absolute path at least two components deep, such as one under ~/tmp/t, and to '
                     'test a guard use a path under ~/tmp/t that you created.')
REDIRECT_WORD = re.compile(r'(?:\d+|&)?[<>]')
SHELL_WORD = re.compile(r'[^\s;&|<>()`]+')
PARAMETER = re.compile(r'\$\{[^{}]*\}')  # the * of ${0%/*} and the [0] of ${a[0]} glob no path
GLOB = re.compile(r'[*?\[]')
DOTDOT = re.compile(r'/\.\.(?![^/])')  # a whole `..` component: not /..hidden
GLOB_REASON = ('Rewrite the path without a glob before "..": Claude Code cannot check where it lands against the read '
               'deny rules and asks a person, even for a read-only command in bypass mode. Name the directory itself, '
               'or list it first and use the result.')


def mask(line, quote, ansi=False):
    """Blank quoted text and comments to '_' (same length, so positions line up); return it and the quote left open.
    With `ansi`, a $'...' string is told from '...': a \\' does not end it, and its open quote is "$'"."""
    out, i = [], 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == '\\' and quote != "'" and i + 1 < len(line):
                out.append('__')
                i += 2
                continue
            if ch == quote[-1]:
                quote = ''
            out.append('_')
        elif ansi and line.startswith(('$$', "$'"), i):  # $$ is the process ID: the ' of $$'...' is a plain one
            quote = '' if line[i + 1] == '$' else "$'"
            out.append('$_' if quote else '$$')
            i += 2
            continue
        elif ch == '\\' and i + 1 < len(line):
            out.append('__')
            i += 2
            continue
        elif ch in '\'"':
            quote = ch
            out.append('_')
        elif ch == '#' and (i == 0 or line[i - 1] in ' \t;&|('):
            out.append('_' * (len(line) - i))
            break
        else:
            out.append(ch)
        i += 1
    return ''.join(out), quote


def words(segment):
    segment = re.sub(r'(?<![\w-])[A-Za-z_][\w-]*\(\)', ' ', segment)  # a function header, as in `f() { cat > out <<EOF`
    w = [x for x in segment.replace('(', ' ').replace('{', ' ').split() if not ENV.match(x)]
    while w and (w[0] in PREFIX or REDIRECT_OP.match(w[0]) or w[0].startswith(('>', '1>', '&>'))):
        w = w[2:] if REDIRECT_OP.match(w[0]) else w[1:]  # `> f cat` skips the operator and its target
    return [os.path.basename(w[0])] + w[1:] if w else []


def unwrapped(w):
    """What words() returns, past shell keywords (if, while), wrappers (nohup, nice -n 5, timeout 10) and their options."""
    i, duration = 0, False
    while i < len(w):
        name = os.path.basename(w[i])
        if re.match(r'-p?[vV]', w[i]):
            return []  # command -v cat: runs nothing
        if w[i].startswith('-'):
            i += 2 if w[i] in WRAPPER_ARG else 1
        elif REDIRECT_OP.match(w[i]):
            i += 2
        elif w[i].startswith(('>', '1>', '&>')):
            i += 1
        elif duration:
            i, duration = i + 1, False
        elif name in WRAPPERS:
            i, duration = i + 1, name in ('timeout', 'gtimeout')
        else:
            return [name] + w[i + 1:]
    return []


def background_parts(shown, a, b):
    """The span a..b of a masked line, then each part of it when a lone & splits it (`make & cat > f`)."""
    at = [m.start() for m in BACKGROUND.finditer(shown, a, b)]
    return [(a, b)] + (list(zip([a] + [i + 1 for i in at], at + [b])) if at else [])


def is_file(target):
    return not NOT_A_FILE.match(target.strip('\'"'))


def writes_file(segment, original):
    """A cat with a stdout redirect to a file, or a tee with a file argument. `segment` is the masked text, `original`
    the same span unmasked, where a quoted target such as "/dev/null" can still be read."""
    blank = re.compile(r'[<>]\([^)]*\)')  # process substitution is not a file
    segment = blank.sub(lambda m: ' ' * len(m.group(0)), segment)
    original = original[:len(segment)]
    w = unwrapped(words(segment))
    if w[:1] == ['cat']:
        return any(is_file(original[m.start(2):m.end(2)]) for m in REDIRECT.finditer(segment)
                   if not (m.group(1) and re.fullmatch(r'\d+|-', m.group(2))))  # >&2 is not a file
    if w[:1] == ['tee']:
        tokens = [(m.group(0), original[m.start():m.end()]) for m in re.finditer(r'\S+', segment)]
        start = next((i for i, (t, _) in enumerate(tokens) if os.path.basename(t.lstrip('({')) == 'tee'), -1) + 1
        return any(is_file(o) for t, o in tokens[start:]
                   if t != '--' and not t.startswith(('-', '<', '&')) and not FD_REDIRECT.match(t))
    return False


def end_word(m):
    """The word that ends this heredoc's body: bash's quote removal ($'...' escapes beyond \\x are rare in a delimiter)."""
    out = []
    for part in re.findall(WORD_PART, m.group(2)):
        if part.startswith("$'"):
            out.append(re.sub(r'\\(.)', r'\1', part[2:-1]))
        elif part[0] == "'":
            out.append(part[1:-1])
        elif part[0] == '"':
            out.append(re.sub(r'\\([$`"\\])', r'\1', part[1:-1]))  # in "...", \ escapes only these
        elif part[0] == '\\':
            out.append(part[1:])
        else:
            out.append(part)
    return ''.join(out)


def in_arithmetic(text):
    """For each position of text: whether it sits inside (( ... )) or $(( ... )), where << is a shift. Only a (( closed
    by )) is arithmetic: bash reads ((cmd) ) and an unclosed (( as subshells, and ${x//((/} is no arithmetic either."""
    close, opened = {}, []
    for i, ch in enumerate(text):
        if ch == '(':
            opened.append(i)
        elif ch == ')' and opened:
            close[opened.pop()] = i
    depth = [0] * (len(text) + 1)
    for i, j in close.items():
        if close.get(i + 1) == j - 1:  # (( ... )) with no gap between the closing parentheses
            depth[i + 2] += 1
            depth[j] -= 1
    inside, level = [], 0
    for d in depth:
        level += d
        inside.append(level > 0)
    return inside


def heredocs(line, shown):
    """The << operators in a line, not the shift in $((1<<2)). Parentheses count outside quotes and comments; for a <<
    inside double quotes, where $((...)) still expands, within that string (so each string is scanned once)."""
    unquoted, quoted = in_arithmetic(shown), {}
    found = []
    for m in HEREDOC.finditer(line):
        if shown[m.start()] == '<':
            shift = unquoted[m.start()]
        else:
            q = line.rfind('"', 0, m.start()) + 1
            if q not in quoted:
                quoted[q] = in_arithmetic(DOUBLE_QUOTED.match(line, q).group(0))
            shift = m.start() - q < len(quoted[q]) and quoted[q][m.start() - q]
        if not shift:
            found.append(m)
    return found


def _line_continuation(line, quote, ansi=False):
    """Return (continued, next_quote) for whether line ends with an unescaped backslash outside single quotes/comments."""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == '\\' and quote != "'":
                if i + 1 == len(line):
                    return quote == '"', quote  # $'...' keeps a backslash and the newline after it
                i += 2
                continue
            if ch == quote[-1]:
                quote = ''
        elif ansi and line.startswith(('$$', "$'"), i):
            quote = '' if line[i + 1] == '$' else "$'"
            i += 2
            continue
        elif ch == '\\':
            if i + 1 == len(line):
                return True, quote
            i += 2
            continue
        elif ch in '\'"':
            quote = ch
        elif ch == '#' and (i == 0 or line[i - 1] in ' \t;&|('):
            return False, quote
        i += 1
    return False, quote


def code_lines(command):
    """(line, its masked form, its heredoc operators) for every line that is not a heredoc body. A command with an escaped
    quote and a $'...' string is read twice: as if $'...' were '...', where the \\' ends it, then as the shell does. The
    first reading is wrong, but it only adds denials, and dropping it would let through what it has always denied."""
    yield from read_lines(command, False)
    if "$'" in command and "\\'" in command:
        yield from read_lines(command, True)


def read_lines(command, ansi):
    pending, quote = [], ''  # heredocs whose bodies follow (delimiter, strip tabs); a quote left open by a line
    buf, cont_quote = '', ''
    for line in command.split('\n'):  # bash ends lines at \n only, not at \r or \f
        if pending:
            delimiter, strip = pending[0]
            if (line.lstrip('\t') if strip else line) == delimiter:
                pending.pop(0)
            continue
        continued, cont_quote = _line_continuation(line, cont_quote if buf else quote, ansi)
        if continued:
            buf += line[:-1]
            continue
        if buf:
            line = buf + line
            buf = ''
        shown, quote = mask(line, quote, ansi)
        found = heredocs(line, shown)
        ops = [m for m in found if shown[m.start()] == '<']  # outside quotes and comments
        # "$(cat <<'EOF' ...)" (a commit message): skip that body too, though the heredoc only feeds the substitution
        pending.extend((end_word(m), m.group(1) == '-') for m in found
                       if shown[m.start()] == '_' and '$(' in line[line.rfind('"', 0, m.start()):m.start()])
        pending.extend((end_word(m), m.group(1) == '-') for m in ops)
        yield line, shown, ops
    if buf:
        shown, quote = mask(buf, quote, ansi)
        found = heredocs(buf, shown)
        ops = [m for m in found if shown[m.start()] == '<']
        yield buf, shown, ops


def glob_before_dotdot(command):
    for _, shown, _ in code_lines(command):  # masked text, so only unquoted globs count
        for word in SHELL_WORD.findall(PARAMETER.sub('_', shown)):
            glob = GLOB.search(word)
            if glob and DOTDOT.search(word, glob.end()):
                return True
    return False


def file_heredoc(command):
    for line, shown, ops in code_lines(command):
        if not ops:
            continue
        plain = line
        for m in ops:
            gap = ' ' * (m.end() - m.start())
            shown = shown[:m.start()] + gap + shown[m.end():]
            plain = plain[:m.start()] + gap + plain[m.end():]
        cuts = list(SEGMENT.finditer(shown))
        starts = [0] + [c.end() for c in cuts]
        ends = [c.start() for c in cuts] + [len(shown)]
        for m in ops:
            at = max(i for i, s in enumerate(starts) if s <= m.start())
            parts = [(a, b) for a, b in background_parts(shown, starts[at], ends[at]) if a <= m.start() < b]
            if any(writes_file(shown[a:b], plain[a:b]) for a, b in parts):
                return True
            piped = at < len(cuts) and cuts[at].group(0) in ('|', '|&')
            if (piped and any(unwrapped(words(shown[a:b]))[:1] == ['cat'] for a, b in parts)
                    and any(writes_file(shown[a:b], plain[a:b])  # the next segment, whole and up to its first &
                            for a, b in background_parts(shown, starts[at + 1], ends[at + 1])[:2])):
                return True  # cat <<EOF | tee file
    return False


def command_words(w):
    """The words of a command run through sudo: its options (-n, -u user, --) are skipped."""
    i = 0
    while i < len(w) and os.path.basename(w[i]) == 'sudo':
        i += 1
        while i < len(w) and w[i].startswith('-'):
            i += 2 if w[i] in SUDO_ARG else 1
    return [os.path.basename(w[i])] + w[i + 1:] if i < len(w) else []


def shell_runs_string(w):
    """Whether a shell command line has a flag cluster with c (-c, -lc, -ec): the next word is a script."""
    return any(x.startswith('-') and not x.startswith('--') and 'c' in x for x in w[1:])


def runs_shell_string(w):
    """Whether the command is, or runs (podman run img sh -c, ssh host bash -lc), a shell given a script string."""
    at = next((i for i, x in enumerate(w) if os.path.basename(x) in SHELL_C), -1)
    return at >= 0 and shell_runs_string(w[at:])


def before_comment(text, shown):
    """text up to a comment, which `shown` (the masked text) blanks to the end of the line after real whitespace."""
    for i, ch in enumerate(text):
        if ch == '#' and shown[i] == '_' and (i == 0 or shown[i - 1] in ' \t;&|('):
            return text[:i]
    return text


def shell_words(text):
    """The words of a command segment with quotes and backslashes removed ("/My Dir/f" is one word); split on
    whitespace alone when a quote is left open."""
    try:
        return shlex.split(text)
    except ValueError:
        return re.findall(r'\S+', text)


def word_pairs(text, shown):
    """(word, masked word) for each whitespace-separated span of the segment: the word has its quotes removed, the masked
    word is the same span of `shown`, where quoted text is all `_`, so a word that is only quoted text is no command."""
    shown = shown[:len(text)]
    pairs = []
    for m in re.finditer(r'\S+', shown):
        span = text[m.start():m.end()]
        words = shell_words(span) if re.search(r'[\'"\\]', span) else [span]  # a plain word needs no quote parsing
        pairs.append((words[0] if len(words) == 1 else span, m.group(0)))
    return pairs


def removal_command(text, shown):
    """(name, arguments) when the command of this segment is rm or rmdir, written as `(rm`, `$(rm`, a backtick, or `\\rm`
    (the masked words hide a backslash), or behind nice, nohup, timeout N, sudo, env or a shell keyword; else None. Text
    inside quotes, such as a commit message line that starts with rm, is no command: `shown` is the masked segment."""
    pairs = word_pairs(text, shown)
    tokens = [word for word, _ in pairs]
    i = 0
    while i < len(tokens):
        if tokens[i][:1] in ('$', '(', '`', '\\', '{'):  # only the command word is cleaned, not the arguments
            tokens[i] = re.sub(r'^(?:\$\(|[(`\\{])+', '', tokens[i])
        t = os.path.basename(tokens[i]) if '/' in tokens[i] else tokens[i]
        is_env = '=' in tokens[i] and ENV.match(tokens[i])
        if not tokens[i]:
            tokens.pop(i)
            pairs.pop(i)
        elif is_env and re.search(r'=(?:\$\(|`)[^=]', tokens[i]):  # x=$(rm ...): the command is inside
            tokens[i] = re.split(r'=(?:\$\(|`)', tokens[i], maxsplit=1)[1]
        elif is_env or t in PREFIX or t == 'nohup':
            i += 1
        elif t == 'sudo':
            i += 1
            while i < len(tokens) and tokens[i].startswith('-'):
                i += 2 if tokens[i] in SUDO_ARG else 1
        elif t == 'nice':
            i += 3 if tokens[i + 1:i + 2] == ['-n'] else 1
        elif t == 'timeout':
            i += 1
            while i < len(tokens) and tokens[i].startswith('-'):
                i += 2 if tokens[i] in ('-s', '-k') else 1
            i += 1  # the duration
        else:
            break
    if i < len(tokens) and os.path.basename(tokens[i]) in ('rm', 'rmdir') and set(pairs[i][1]) != {'_'}:
        return os.path.basename(tokens[i]), removal_arguments(tokens[i + 1:])
    return None


def rm_arguments(text, name='rm'):
    tokens = shell_words(text)
    return removal_arguments(next((tokens[i + 1:] for i, t in enumerate(tokens) if os.path.basename(t) == name), []))


def removal_arguments(args):
    out, skip = [], False
    for t in args:  # a redirect's target (>> "$LOG", 2>$ERR) is not removed
        if skip:
            skip = False
        elif REDIRECT_WORD.match(t):
            skip = bool(re.fullmatch(r'(?:\d+|&)?>>?|<', t))
        else:
            out.append(t)
    return out


def mac_prompt(command):
    """The reason for a command that raises an OS-level prompt or an unverifiable removal, else None."""
    script_rm = []  # whether a multi-line command has a run-time rm anywhere, found once
    scripted = []  # whether the whole command mentions application scripting, found once, for a heredoc body
    for line, shown, ops in code_lines(command):
        cuts = list(SEGMENT.finditer(shown))
        starts = [0] + [c.end() for c in cuts]
        ends = [c.start() for c in cuts] + [len(shown)]
        for a, b in (part for span in zip(starts, ends) for part in background_parts(shown, *span)):
            w = command_words(words(shown[a:b]))
            if not w:
                continue
            name = ''.join(command_words(unwrapped(w))[:1])
            text = before_comment(line[a:b], shown[a:b])
            if name == 'sfltool':
                return SFLTOOL_REASON
            if name == 'osascript':
                if ops and not scripted:
                    scripted.append(bool(OSASCRIPT.search(command)))  # a heredoc body is not on this line
                if OSASCRIPT.search(text) or (ops and scripted[0]):
                    return OSASCRIPT_REASON
            removal = removal_command(text, shown[a:b])
            if not removal and name in ('rm', 'rmdir'):
                removal = (name, rm_arguments(text, name))
            if removal:
                name, targets = removal[0], [x.strip('\'"') for x in removal[1]]
                if name == 'rm' and any('$' in x for x in targets):
                    return RM_REASON
                targets = [x.rstrip(');}`') for x in targets]  # (rm -rf /tmp), $(rm ...), `rm ...`, { rm ...; }
                paths = [posixpath.normpath(re.sub(r'^/+', '/', x)) for x in targets if x and not x.startswith('-')]
                if name == 'rmdir' and any(RMDIR_CWD.fullmatch(x) for x in paths):
                    return RMDIR_CWD_REASON
                if any(ROOT_LEVEL.fullmatch(x) for x in paths):
                    return ROOT_LEVEL_REASON
            if runs_shell_string(w):
                if '\n' not in command:
                    found = RM_RUNTIME.search(text)
                else:  # a script may span lines: the whole command, searched once
                    if not script_rm:
                        script_rm.append(bool(RM_RUNTIME.search(command)))
                    found = script_rm[0]
                if found:
                    return RM_REASON
    return None


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or event.get('tool_name') != 'Bash':
        return 0
    tool_input = event.get('tool_input')
    command = tool_input.get('command') if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0
    if file_heredoc(command):
        reason = REASON
    elif MAKE_DOLLAR.search(command):
        reason = MAKE_REASON
    elif ZSH_FLAG.search(command):
        reason = ZSH_FLAG_REASON
    else:
        reason = GLOB_REASON if glob_before_dotdot(command) else mac_prompt(command)
    if reason:
        json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                          'permissionDecisionReason': reason}}, sys.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
