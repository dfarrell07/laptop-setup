#!/usr/bin/env python3
"""Claude Code PreToolUse hook on Bash: deny commands that would make Claude Code ask a person, or leave an agent with
nothing to wake it. It only ever denies, each time with the rewrite to use, so the agent retries.

The text is read once: quoted text, comments and heredoc bodies are masked (so a command that is merely mentioned in
them passes), the command is cut into segments at separators, each segment's command word is found behind wrappers
(env, command, exec, sudo, nice, timeout, ...) and the script of an `sh -c`/`bash -o pipefail -c` string is judged the
same way, to a depth of 8.

Commands that make Claude Code's removal check ask a person it cannot reach, bypass mode included
(docs/prompt-free-agents.md):
- `cat`/`tee` heredocs that write a local file (also after `&`, `if`, nohup, time, nice, exec, env, command). Literal
  data in a heredoc trips the check (make's `$$(`, for one); the Write tool takes the same content with no shell
  parsing, and the Edit tool appends. Heredocs that feed a program (git commit -F -, python3 -, ssh host sh -s,
  kubectl apply -f -) and `sudo tee` pass.
- A path with a glob before `..` (`a/*/../b`): the shell expands it before the file is opened, so the read deny rules
  cannot be checked (reproduced on 2.1.340).
- make's `$$(` or `$${` anywhere in the command (reproduced on 2.1.333 to 2.1.345; a background subagent waited 87
  minutes on one). To a shell `$$` is the process ID, so these are almost never meant; a plain `$(`, `${` or `$$VAR` passes.
- zsh parameter-expansion flags (`${(z)x}`, `${(k)m}`, `${(s:,:)x}`).
- A command whose own side effect is an operating-system prompt: `sfltool` (macOS asks for an administrator password),
  `osascript` that scripts another application, `rm` with a run-time (`$`) target, `rmdir .` (or `..`), and `rm` or
  `rmdir` of `/` or of `/` plus one path component, judged after the path is normalised.

Commands that leave an agent with nothing to wake it (Gym Swim idled 30 minutes on both, 2026-12-15; docs/
agent-config.md § "Waiting"):
- `pkill -f PATTERN`, which kills your own watchers and other sessions' jobs that match.
- A detaching command (`&`, nohup, setsid, disown) inside a run_in_background call: the call itself is the job, and
  the harness reports the launcher shell as done. A `wait` in the command keeps it a tracked job, so it passes.
- A wait loop with no deadline (`until grep -q MARK log; do sleep 5; done`). `timeout`, `SECONDS`, `date +%s`,
  `deadline` or `kill -0` inside the loop, or a `timeout` before its shell, count as a deadline.

A detached job in a foreground call is not denied: the Stop hook (agent-handoff stop) catches a turn that ends with
nothing to wake it.
"""
import bisect
import functools
import json
import os
import posixpath
import re
import sys

# <<EOF, <<-'EOF', <<"END-PY", <<\EOF, <<E"OF", <<$'EOF'; not the <<< of a here-string. The whole word is the delimiter
# once its quoting is removed, the \r of a CRLF line included, so a CRLF command's body ends at EOF\r.
WORD_PART = r'\$\'(?:[^\'\\]|\\.)*\'|\'[^\']*\'|"(?:[^"\\]|\\.)*"|\\.|[^ \t\n;&|<>()\'"\\]'
HEREDOC = re.compile(rf'(?<!<)<<(?!<)(-?)[ \t]*((?:{WORD_PART})+)')
# where one command ends and the next begins: && || | |& ; newline ` ( ) a single & (not the & of 2>&1, >&2, &>f) and a
# { or } standing alone as a word (not `${x}`, `{a,b}` or find's `{}`)
SEPARATOR = re.compile(r'&&|\|\||\|&|[;\n`()]|(?<!>)\||(?<![<>&|])&(?![>&])|(?<![^\s;&|()`])[{}](?![^\s;&|()`])')
GROUP_WORDS = re.compile(r'(?<![\w$-])(?:if|while|until|for|case|fi|done|esac)(?=$|[\s;&|()`<>])')  # the words that open and close a compound command
CLOSERS = {'{': '}', '(': ')'}
COMPOUND_OPEN = {'if': 'fi', 'while': 'done', 'until': 'done', 'for': 'done', 'case': 'esac'}
PIPELINE_END = re.compile(r'&&|\|\||[;\n`]|(?<![<>&|])&(?![>&])')  # SEPARATOR without |, |&, parentheses and braces
NAMED_FD = re.compile(r'\{[A-Za-z_][A-Za-z0-9_]*\}')
ASSIGN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\+?=')
EXPANSION = re.compile(r'(?:\$(?:\{[^{}]*\}|[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]))+')
KEYWORDS = {'!', 'if', 'then', 'elif', 'else', 'while', 'until', 'do', 'builtin'}
# wrappers that run the command after their options (and, for timeout, a duration), with the options that take a value
WRAPPERS = {'sudo': {'-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U', '-r', '-t', '--user', '--group', '--host', '--prompt',
                     '--chdir', '--chroot', '--role', '--type', '--other-user', '--close-from', '--command-timeout'},
            'doas': {'-u', '-C'}, 'env': {'-u', '-C', '--unset', '--chdir'}, 'nice': {'-n', '--adjustment'},
            'ionice': {'-c', '-n', '-p', '--class', '--classdata', '--pid'}, 'exec': {'-a'},
            'stdbuf': {'-i', '-o', '-e', '--input', '--output', '--error'}, 'timeout': {'-s', '-k', '--signal', '--kill-after'},
            'gtimeout': {'-s', '-k', '--signal', '--kill-after'}, 'time': {'-f', '-o', '--format', '--output'},
            'command': set(), 'nohup': set(), 'setsid': set()}
SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh', 'ash'}
SHELL_VALUED = {'--rcfile', '--init-file', '-o', '-O', '+o', '+O'}  # options of a shell that take the next word
NOT_RUN = {'echo', 'printf', 'grep', 'rg'}  # commands whose arguments are text, not a shell to run
MAX_DEPTH = 8
MAX_CARRY = 16  # open parentheses a line passes on to the next, for a << that may be a shift
MAX_JUDGED = 20_000  # characters: a longer command is not judged for waiting, so the hook can never stall a tool call
# stdout (bare, 1>, &> or >&) to a target; 2>, >&N and >(process substitution) are not file writes of the heredoc text
REDIRECT = re.compile(r'(?:^|(?<=[\s;&|(])|(?<=[^\s;&|()<>\d]))(?:1|&)?(?P<op>>>?)\|?(?P<amp>&?)\s*(?P<target>[^\s&|;<>()][^\s&|;<>]*)')
NOT_A_FILE = re.compile(r'^/dev/(?:null|stdout|stderr|fd/\d+|tty)$')
REASON = ('Write this file with the Write tool, not a Bash heredoc: Claude Code\'s removal check misreads some heredoc '
          'bodies (make\'s $$( for one) and then asks a person, even in bypass mode. Run the rest of the command '
          'separately once the file exists.')
APPEND_REASON = REASON + ' To add to an existing file, use the Edit tool.'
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
PARAMETER = re.compile(r'\$\{[^{}]*\}')  # the * of ${0%/*} and the [0] of ${a[0]} glob no path
# an extended or zsh glob group, not a subshell or a command: !(keep), *(N), @(a|b), +(x); it splits no command
GLOB_GROUP = re.compile(r'(?<![$<>])[?*+@!]?\([^()\n;&]*\)')  # a candidate: one that starts a command is a subshell, not a glob
CASE_ENDERS = ('fi', 'done', 'esac', 'in')  # the words an `esac` may follow without a separator
COMMAND_WORDS = ('then', 'do', 'else', 'elif', 'if', 'while', 'until', '!')  # after one of these a command starts
SHELL_WORD = re.compile(r'[^\s;&|<>()`]+')
GLOB = re.compile(r'[*?\[]')
DOTDOT = re.compile(r'/\.\.(?![^/])')  # a whole `..` component: not /..hidden
GLOB_REASON = ('Rewrite the path without a glob before "..": Claude Code cannot check where it lands against the read '
               'deny rules and asks a person, even for a read-only command in bypass mode. Name the directory itself, '
               'or list it first and use the result.')
NEST_REASON = ('Do not nest shell -c strings more than %d deep: neither Claude Code nor this hook can verify what such a '
               'command runs. Write the script to a scratchpad file with the Write tool and run that file.' % MAX_DEPTH)
DETACH_REASON = ('This call runs in the background, so the call itself is the job: remove the trailing `&` (and nohup, setsid, '
                 'disown, a `( ... ) &` wrapper) and run the job directly. The harness then sends one notice when the job '
                 'really ends, with its exit code. A wrapper that detaches makes the call end at once with a "completed '
                 'exit 0" notice for the launcher shell while the real job runs unwatched. To run parts in parallel, '
                 'start them with & and end the command with `wait`.')
LOOP_REASON = ('A wait loop with no deadline can run forever and nothing would wake you (the marker may never appear: a rerun '
               'truncated the log, the producer died, the pattern is wrong). Use `agent-wait` as the background job: '
               '`agent-wait --timeout 45m file LOG REGEX --pid PID`, `agent-wait pid PID` or `agent-wait cmd TEST` '
               '(it ends with WAIT-DONE, WAIT-TIMEOUT or WAIT-DEAD). If you write the loop yourself, bound it: '
               '`end=$((SECONDS+2700)); until COND || [ $SECONDS -ge $end ]; do sleep 5; done`.')
BOUNDED = re.compile(r'\btimeout\b|\bSECONDS\b|date\s+\+%s|\bdeadline\b|\bkill\s+-0\b', re.I)
LOOP_AFTER = r'(?:^|[;&|(){}!\n"\']|\bdo|\bthen|\belse|\belif|\bif|\btime)[^\S\n]*'  # what a loop's word may follow
LOOP_START = re.compile(LOOP_AFTER + r'((?:until|while)\b)')
LOOP_END = re.compile(r'(?:[;\n]|(?<![&>|<])&(?![&>]))[^\S\n]*done\b')  # a loop body runs to the done that matches its start
LOOP_OPEN = re.compile(LOOP_AFTER + r'((?:until|while|for|select)\b)')
SLEEP_WORD = re.compile(r'\bsleep\b')
FULL_FLAG = re.compile(r'^-(?:[a-zA-Z]*f[a-zA-Z]*|-full)$')
KILL_REASON = ('`pkill -f` matches every command line that contains the pattern: your own watchers and other sessions\' jobs '
               'too (a `pkill -f \'gmake gate\'` killed Gym Swim\'s waiter). Stop a background job you started with TaskStop, '
               'or kill the one pid you recorded (`kill PID`).')
# a command, not `echo if wait` or wait-for-it; `(wait)` waits in a subshell, which has no jobs
WAIT_WORD = re.compile(r'(?:^|[;&|){}\n])[^\S\n]*(?:(?:do|then|else|elif|if)[^\S\n]+)?(?:![^\S\n]+)?wait(?=[\s;&|(){}<>]|$)')
FD_REDIRECT = re.compile(r'\d{0,3}[<>]&\d{0,3}-?|&>>?')  # 2>&1 and &> are not command separators
DETACH_WORD = re.compile(r'(?:^|[;&|(){}\n])[^\S\n]*(?:(?:do|then|else|elif|if)[^\S\n]+)?(?:nohup|setsid|disown)\b')
DISOWN_WORD = re.compile(r'\bdisown\b')  # takes the job out of the table `wait` reads
PROMPT, KILL, DETACH, LOOP = range(4)  # what to say when several checks deny: the order of these


def mask(line, quote):
    """Blank quoted text and comments to '_' (same length, so positions line up). Returns (masked line, the quote left
    open, where a comment starts or the line's length, whether the line ends in a live backslash that joins the next
    line). A quote is ', " or $' (ANSI-C: a backslash escapes the next character, \\' included)."""
    out, i, n, dollars = [], 0, len(line), 0
    cut, continued = n, False
    parens, shut = [], -1  # on this line: whether each open ( is part of a word ($( <( @( a=( ), and where a subshell ) closed
    while i < n:
        ch = line[i]
        if quote:
            if ch == '\\' and quote != "'":
                if i + 1 < n:
                    out.append('__')
                    i += 2
                    continue
                continued = quote == '"'
            elif ch == quote[-1]:
                quote = ''
            out.append('_')
        elif ch == '\\':
            if i + 1 < n:
                out.append('__')
                i += 2
                dollars = 0
                continue
            continued = True
            out.append(ch)
        elif ch in '\'"':
            quote = "$'" if ch == "'" and dollars % 2 else ch  # $'..' needs an odd run of $: $$'..' is a pid, then a quote
            out.append('_')
            dollars = 0
        elif ch == '#' and (i == 0 or line[i - 1] in ' \t;&|(' or shut == i - 1):
            cut = i
            out.append('_' * (n - i))
            break
        else:
            if ch == '(':
                parens.append(line[i - 1:i] in tuple('$<>@?*+!=') or (line[i - 1:i] == '(' and bool(parens) and parens[-1]))
            elif ch == ')' and parens and not parens.pop():
                shut = i
            out.append(ch)
            dollars = dollars + 1 if ch == '$' else 0
        i += 1
    return ''.join(out), quote, cut, continued


def is_file(target):
    return not NOT_A_FILE.match(target.strip('\'"'))


ANSI_ESCAPE = re.compile(r'x([0-9a-fA-F]{1,2})|([0-7]{1,3})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|c(.)|(.)', re.S)
ANSI_SIMPLE = {'a': '\a', 'b': '\b', 'e': '\x1b', 'E': '\x1b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t', 'v': '\v',
               '\\': '\\', "'": "'", '"': '"', '?': '?'}


def ansi_escape(span, i):
    """(text, next index) for the escape after the backslash at span[i - 1] in $'...': \\xHH, \\NNN, \\uHHHH and \\UHHHHHHHH
    give their character, \\n and the like theirs, any other escape stays as typed."""
    m = ANSI_ESCAPE.match(span, i)
    hexa, octal, short, long_, ctrl, other = m.groups()
    if hexa or octal or short or long_:
        code = int(hexa or octal or short or long_, 16 if hexa or short or long_ else 8)
        return (chr(code % 256) if octal else chr(code) if code < 0x110000 else ''), m.end()
    if ctrl:
        return chr(ord(ctrl) & 0x1f), m.end()
    return ANSI_SIMPLE.get(other, '\\' + other), m.end()


def dequote(span):
    """One shell word with its quotes and backslashes removed, as the shell reads it: in "..." a backslash escapes only
    $ ` " \\ and a newline; $'...' decodes its escapes (\\x2f is /); a quote left open runs to the end."""
    out, i, n, dollars = [], 0, len(span), 0
    while i < n:
        ch = span[i]
        if ch == '$':
            dollars += 1
        else:
            dollars = 0
        if ch == '\\' and i + 1 < n:
            out.append(span[i + 1])
            i += 2
        elif ch == "'" or (ch == '$' and span[i + 1:i + 2] == "'" and dollars % 2):
            ansi = ch == '$'
            i += 1 + ansi
            dollars = 0
            while i < n and span[i] != "'":
                if ansi and span[i] == '\\' and i + 1 < n:
                    text, i = ansi_escape(span, i + 1)
                    out.append(text)
                    continue
                out.append(span[i])
                i += 1
            i += 1
        elif ch == '"':
            i += 1
            while i < n and span[i] != '"':
                if span[i] == '\\' and i + 1 < n and span[i + 1] in '$`"\\\n':
                    i += 1
                    if span[i] == '\n':
                        i += 1
                        continue
                out.append(span[i])
                i += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def argv(text, shown):
    """(word, masked word) for each word of a segment, without redirections (`>f`, `2>&1`, `<in`, `<<EOF`) and their
    operands. The word has its quotes removed; the masked word is the same span of `shown`, where quoted text is all `_`,
    so a word that is only quoted text is no command."""
    flat = shown.replace('&>', ' >').replace('>&', '> ').replace('<&', '< ').replace('>|', '> ')
    pairs, end, skip = [], -1, False
    for m in re.finditer(r'[<>]+|[^\s<>]+', flat):
        token = m.group(0)
        if token[0] in '<>':
            if pairs and end == m.start() and (pairs[-1][0].isdigit() or NAMED_FD.fullmatch(pairs[-1][0])):
                pairs.pop()  # the descriptor in `2>f` or `{fd}>f`
            skip = True
        elif skip:
            skip = False
        else:
            span = text[m.start():m.end()]
            pairs.append((dequote(span) if re.search(r'[\'"\\]', span) else span, shown[m.start():m.end()]))
        end = m.end()
    return pairs


def empty_word(word, shown):
    """The word is only expansions, so it may well be empty: ${SUDO:-} pkill ..., $(echo) ls."""
    return word[:1] in '$`' and (set(shown) == {'_'} or EXPANSION.fullmatch(word) is not None)


def blank_run(pairs, i):
    """The index of the word after the run of possibly empty words that starts at pairs[i] when it is a wrapper or pkill
    (the run is read past, once), else 0: before any other command the word is a program name (`$GIT rm $x`), not a blank."""
    while i < len(pairs) and empty_word(*pairs[i]):
        i += 1
    return i if i < len(pairs) and (os.path.basename(pairs[i][0]) in WRAPPERS or os.path.basename(pairs[i][0]) == 'pkill') else 0


def resolve(pairs):
    """(index of the command word, names of the wrappers before it) for a segment's words: past VAR=value, shell keywords
    (`if`, `!`, `do`) and wrappers with their options (sudo -u root, env -i -u X, nice -n 5, timeout -k 5 10, exec -a x);
    None when there is no command."""
    i, chain = 0, []
    while i < len(pairs):
        word = pairs[i][0]
        base = os.path.basename(word) if '/' in word else word
        if ASSIGN.match(word) or base in KEYWORDS:
            i += 1
        elif empty_word(*pairs[i]) and blank_run(pairs, i):
            i = blank_run(pairs, i)  # a word that is only an expansion (${SUDO:-} pkill ...) may well be empty
        elif base in WRAPPERS:
            chain.append(base)
            i += 1
            while i < len(pairs) and pairs[i][0].startswith('-') and (pairs[i][0] != '-' or base == 'env'):  # env - clears the environment
                option = pairs[i][0]
                if base == 'command' and re.fullmatch(r'-p*[vV][pvV]*', option):
                    return None  # command -v cat: runs nothing
                i += 2 if option in WRAPPERS[base] else 1
                if option == '--':
                    break
            if base in ('timeout', 'gtimeout'):
                i += 1  # the duration
        else:
            return i, chain
    return None


def stage(text, shown):
    """(name, wrappers, words) of a segment's command: the words run from the command word on. The name is '' when there
    is no command or it is quoted text with a space in it."""
    pairs = argv(text, shown)
    if pairs and pairs[-1][1].endswith('}') and pairs[-1][1].count('}') > pairs[-1][1].count('{'):  # ... -f} is the flag -f
        pairs[-1] = pairs[-1][0][:-1], pairs[-1][1][:-1]
    for _ in range(4):  # zsh runs {rm -rf /tmp}, {sudo rm -rf /tmp} and `then {rm -rf /tmp}` too: the brace joins the command word
        found = resolve(pairs)
        if not found or pairs[found[0]][1][:1] != '{' or len(pairs[found[0]][1]) < 2:
            break
        pairs[found[0]] = pairs[found[0]][0][1:], pairs[found[0]][1][1:]
    if not found:
        return '', [], []
    at, chain = found
    word, masked = pairs[at]
    words = [w for w, _ in pairs[at:]]
    return ('' if set(masked) == {'_'} and re.search(r'\s', word) else os.path.basename(word)), chain, words


def writes_file(shown, text):
    """'write' or 'append' for a segment that is a cat with a stdout redirect to a file, or a tee with a file argument or redirect
    (not sudo's: the redirect and the file belong to the user's shell); else ''. `shown` is the masked text, `text`
    the same span unmasked, where a quoted target such as "/dev/null" can still be read."""
    shown = blank_substitutions(shown, '<>')
    name, chain, words = stage(text, shown)
    args = words[1:]
    if 'sudo' in chain or 'doas' in chain:
        return ''
    ops = [m.group('op') for m in REDIRECT.finditer(shown)
           if is_file(text[m.start('target'):m.end('target')])
           and not (m.group('amp') and re.fullmatch(r'\d+|-', m.group('target')))]  # >&2 is not a file
    kinds = ['append' if op == '>>' else 'write' for op in ops]
    if name == 'tee':  # a file argument, or the stdout redirect of `tee > f`
        options = [a for a in args if a.startswith('-') and a != '-']
        appending = any(a == '--append' or (not a.startswith('--') and 'a' in a) for a in options)
        kinds += ['append' if appending else 'write' for a in args if a != '--' and not a.startswith('-') and is_file(a)]
    elif name != 'cat':
        return ''
    return 'write' if 'write' in kinds else 'append' if kinds else ''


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


SHIFT_SPAN = re.compile(r'\$\{[^}\n]{0,500}\}|\w\[[^\]\n]{0,500}\]')  # ${x:1<<2} and a[1<<2]=0: no heredoc in either


def in_arithmetic(text, carry=''):
    """(inside, carry): for each position of text whether it sits inside (( ... )), $(( ... )), ${ ... } or name[ ... ],
    where << is no heredoc; and the ( still open at its end (they close on a later line: `$(( 1` newline `<< 2 ))`), as
    a string of those parentheses (a space where one is not next to the one before) which `carry` gives back in front of
    the next line. Only a (( closed by )) is arithmetic: bash reads ((cmd) ) and an unclosed (( as subshells."""
    carry = carry + ' ' if carry else ''
    text = carry + text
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
    for m in SHIFT_SPAN.finditer(text):
        depth[m.start()] += 1
        depth[m.end()] -= 1
    inside, level = [], 0
    for d in depth:
        level += d
        inside.append(level > 0)
    left = sorted(opened)[-MAX_CARRY:]
    pending = ''.join(('(' if j == i + 1 else ' (') for i, j in zip([left[0] - 1] + left, left)) if left else ''
    return inside[len(carry):len(text)], pending.lstrip()


def dollar_run(line, i):
    """How many $ come right before line[i]."""
    j = i
    while j and line[j - 1] == '$':
        j -= 1
    slashes = 0
    while j > slashes and line[j - 1 - slashes] == '\\':
        slashes += 1
    return i - j - (slashes % 2 and i > j)  # \$ is a plain $, which no quote follows as ANSI-C


def quote_contexts(line, wanted, quote):
    """For each position in `wanted` (the start of a << that `shown` masks as quoted): (whether it sits in a $( ... ) inside a
    double-quoted string, whether it is a shift in a $(( ... ))), or nothing where it is literal text: inside '...' or $'...',
    a comment, after a backslash, or in no double-quoted string. One pass over the line, which starts inside `quote`."""
    found, i, n = {}, 0, len(line)
    stack = [['code', 0, False]]  # frames: kind, parenthesis depth, whether a double-quoted string encloses it
    if quote == '"':
        stack.append(['dq', 0, True])
    elif quote:  # the rest of a '...' or $'...' string
        while i < n and line[i] != "'":
            i += 2 if quote == "$'" and line[i] == '\\' else 1
        i += 1
    while i < n:
        kind, depth, enclosed = stack[-1]
        c = line[i]
        if i in wanted and enclosed:
            found[i] = kind == 'code', kind == 'arith'
        if kind == 'dq':
            if c == '\\':
                i += 2
                continue
            if c == '"':
                stack.pop()
            elif line.startswith('$((', i):
                stack.append(['arith', 2, True])
                i += 2
            elif line.startswith('$(', i):
                stack.append(['code', 0, True])
                i += 1
        elif kind == 'arith':
            if c == '(':
                stack[-1][1] += 1
            elif c == ')':
                stack[-1][1] -= 1
                if stack[-1][1] == 0:
                    stack.pop()
            elif line.startswith('$(', i):
                stack.append(['code', 0, True])
                i += 1
        elif c == '\\':
            i += 1
        elif c == "'" or (c == '$' and line.startswith("$'", i) and dollar_run(line, i) % 2 == 0):  # $$' is a pid and a quote
            ansi = c == '$'
            i += 1 + ansi
            while i < n and line[i] != "'":
                i += 2 if ansi and line[i] == '\\' else 1
        elif c == '"':
            stack.append(['dq', 0, True])
        elif line.startswith('$((', i):
            stack.append(['arith', 2, enclosed])
            i += 2
        elif c == '#' and (i == 0 or line[i - 1] in ' \t;&|()'):
            break
        elif c == '(':
            stack[-1][1] += 1
        elif c == ')':
            if len(stack) > 1 and depth == 0:
                stack.pop()
            else:
                stack[-1][1] = max(0, depth - 1)
        i += 1
    return found


def heredocs(line, shown, quote='', carry=''):
    """(found, carry): the << operators in a line as (operator, whether it is a command substitution's inside double quotes),
    not a shift in $((1<<2)) and not text that only looks like one ('...', a comment). `quote` is what the line starts
    inside, `carry` the ( still open from the lines before."""
    unquoted, carry = in_arithmetic(shown, carry)
    matches = list(HEREDOC.finditer(line))
    contexts = quote_contexts(line, {m.start() for m in matches if shown[m.start()] != '<'}, quote) if matches else {}
    found = []
    for m in matches:
        if shown[m.start()] == '<':
            if not unquoted[m.start()]:
                found.append((m, False))
        elif m.start() in contexts and not contexts[m.start()][1]:
            found.append((m, contexts[m.start()][0]))
    return found, carry


class EveryOperator:
    def __contains__(self, operator):
        return True


def scan_lines(command, ignore):
    """(rows, unterminated): the rows code_lines gives, and the (line number, offset) of each heredoc operator whose
    delimiter never appears again. An operator in `ignore` opens no body (it is still one of a row's operators)."""
    rows, pending, quote = [], [], ''  # heredocs whose bodies follow (delimiter, strip tabs, operator); a quote left open
    buf, cont_quote, number, arith = '', '', 0, ''  # arith: the ( still open from earlier lines
    for line in command.split('\n'):  # bash ends lines at \n only, not at \r or \f
        number += 1
        if pending:
            delimiter, strip, _ = pending[0]
            if (line.lstrip('\t') if strip else line) == delimiter:
                pending.pop(0)
            continue
        shown, left, cut, continued = mask(line, cont_quote if buf else quote)
        if continued:
            buf += line[:-1]
            cont_quote = left
            continue
        if buf:
            line = buf + line
            buf = ''
            shown, left, cut, _ = mask(line, quote)
        found, arith = heredocs(line, shown, quote, arith)
        quote = left
        ops = [m for m, _ in found if shown[m.start()] == '<']  # outside quotes and comments
        # "$(cat <<'EOF' ...)" (a commit message): skip that body too, though the heredoc only feeds the substitution
        opened = [m for m, in_command in found if (in_command or shown[m.start()] == '<') and (number, m.start()) not in ignore]
        pending.extend((end_word(m), m.group(1) == '-', (number, m.start())) for m in opened)
        rows.append((line, shown, ops, quote, cut))
    if buf:
        shown, left, cut, _ = mask(buf, quote)
        ops = [m for m, _ in heredocs(buf, shown, quote, arith)[0] if shown[m.start()] == '<']
        quote = left
        rows.append((buf, shown, ops, quote, cut))
    return rows, {op for _, _, op in pending}


@functools.lru_cache(maxsize=8)
def code_lines(command):
    """(line, its masked form, its heredoc operators, the quote left open, where its comment starts) for every line that
    is not a heredoc body; a line ending in a backslash is joined to the next. A heredoc whose delimiter never appears
    again (the << of `a[1<<2]=0`, text that only looks like one) opens no body: its lines are code, so none is skipped for
    it; a few such passes at most, then no << opens a body."""
    ignore = set()
    for _ in range(4):
        rows, unterminated = scan_lines(command, ignore)
        if not unterminated:
            return tuple(rows)
        ignore |= unterminated
    return tuple(scan_lines(command, EveryOperator())[0])


def logical(command):
    """(text, shown): the command's code lines joined, comments and heredoc bodies gone; shown is the masked text of the
    same length, with a newline inside quotes masked too, so a quoted script stays within one segment."""
    texts, shows, inside = [], [], False
    for line, shown, _, quote, cut in code_lines(command):
        if texts:
            texts.append('\n')
            shows.append('_' if inside else '\n')
        texts.append(line[:cut])
        shows.append(shown[:cut])
        inside = bool(quote)
    return ''.join(texts), ''.join(shows)


def command_position(shown, at, after=(), closes=()):
    """Whether a word at `at` starts a command: first in the text, after a separator (a closing brace too), or after a keyword
    (then, do, !) that itself does; `after`: words that also count right before it (`fi`, `done`, `in` before an `esac`);
    `closes`: where a glob group already blanked ends, whose `)` is no separator. A brace counts only as a word of its own.
    Scans back from `at`, so a long text costs nothing more per question."""
    for hop in range(3):
        j = at - 1
        while j >= 0 and shown[j] in ' \t':
            j -= 1
        if j < 0 or (shown[j] in ';&|()\n`' and j not in closes) or (
                shown[j] in '{}' and j < at - 1 and (j == 0 or shown[j - 1] in ' \t;&|()\n`')):  # not ${x}, {a,b}, {}, {case}
            return True
        for word in (after if hop == 0 else ()) + COMMAND_WORDS:
            start = j - len(word) + 1
            if start >= 0 and shown[start:j + 1] == word and (start == 0 or not (shown[start - 1].isalnum() or shown[start - 1] in '_-')):
                if word in after:
                    return True
                at = start
                break
        else:
            return False
    return False


def unglob(shown):
    """The extended and zsh glob groups of the masked text (`rm -rf !(keep) /tmp`, `ls *(N)`, `x@(a|b)`, `!(a)!(b)`) blanked to
    underscores, so they split no command. At the start of a command, or after one of its keywords, `!(x)` or `(x)` is a
    subshell, never a glob."""
    blanked = [-1]  # where the last blanked group ended: a group right after it is one too
    closes = set()  # the index of the `)` of each group blanked, which is no separator for the next one

    def blank(m):
        at = m.start()
        before = shown[at - 1] if at else ' '
        if m.group(0) == '()':
            return '()'  # f()(pkill -f gate): the parentheses of a function, never a glob
        if at != blanked[0]:
            if before in ';&|(){`':
                return m.group(0)
            if before in ' \t\n' and (m.group(0)[0] == '(' or command_position(shown, at, closes=closes)):
                return m.group(0)
        blanked[0] = m.end()
        closes.add(m.end() - 1)
        return '_' * len(m.group(0))
    return GLOB_GROUP.sub(blank, shown)


def segments(shown):
    cuts = list(SEPARATOR.finditer(shown))
    return list(zip([0] + [c.end() for c in cuts], [c.start() for c in cuts] + [len(shown)])), cuts


def glob_before_dotdot(command):
    for _, shown, _, _, _ in code_lines(command):  # masked text, so only unquoted globs count
        for word in SHELL_WORD.findall(PARAMETER.sub('_', shown)):
            glob = GLOB.search(word)
            if glob and DOTDOT.search(word, glob.end()):
                return True
    return False


def file_heredoc(command):
    """'write' or 'append' when a heredoc feeds a cat or tee that writes a local file, else ''. Residual, by design: a group
    spread over several lines (`( cat <<EOF` ... `) > out`) is not seen; only a redirect after a closer on the same line is."""
    for line, shown, ops, _, _ in code_lines(command):
        if not ops:
            continue
        blank = list(shown), list(line)  # the operators blanked out, in one pass
        for m in ops:
            for text in blank:
                text[m.start():m.end()] = ' ' * (m.end() - m.start())
        shown, plain = ''.join(blank[0]), ''.join(blank[1])
        shown = blank_substitutions(shown, '<>', keep=[m.start() for m in ops])  # cat <(cat > f <<E ...)
        # with substitutions kept (a cat in `x=$(cat > f <<E ...)`), those inside another blanked (`$(cat $(x) > f <<E)`), and
        # all blanked (`cat >> $(path) <<E`: the heredoc follows the closing parenthesis but belongs to the cat)
        for view in dict.fromkeys([unglob(blank_below(shown, level)) for level in range(4)] + [unglob(shown)]):  # as judge() does
            spans, cuts = segments(view)
            starts = [a for a, _ in spans]
            writes = {}  # one answer per segment, not one per operator in it

            def writes_in(at):
                if at not in writes:
                    writes[at] = writes_file(view[slice(*spans[at])], plain[slice(*spans[at])])
                return writes[at]

            def piped_to(at):  # the segment a pipe after segment `at` feeds, past the { or ( that opens a group around it
                j = at + 1
                while j < len(spans) - 1 and not view[slice(*spans[j])].strip() and cuts[j].group(0) in ('{', '('):
                    j += 1
                return j if j < len(spans) and at < len(cuts) and cuts[at].group(0) in ('|', '|&') else 0

            def feeds_cat(at):
                if ('cat', at) not in writes:
                    writes['cat', at] = piped_to(at) if stage(plain[slice(*spans[at])], view[slice(*spans[at])])[0] == 'cat' else 0
                return writes['cat', at]

            def group_writes(at):  # ( cat <<EOF ) > f, { cat <<EOF; } > f, if ...; fi > f: the group's redirect is the cat's
                if ('group', at) in writes:
                    return writes['group', at]
                writes['group', at] = ''
                seg = view[slice(*spans[at])]
                if not REDIRECT.search(seg) and stage(plain[slice(*spans[at])], seg)[0] == 'cat':
                    closed = False
                    for j in range(at + 1, min(at + 9, len(spans))):  # a few closers at most: `( ( cat <<E ) ) > f`
                        cut = cuts[j - 1].group(0)
                        if closed and cut not in (')', '}'):  # `( cat <<E ) && > f` makes that file empty: no group's redirect
                            if cut in ('|', '|&') and (target := piped_to(j - 1)):
                                writes['group', at] = writes_in(target)  # ( cat <<E ) | tee f
                            break
                        text = view[slice(*spans[j])]
                        after = re.sub(r'^\s*(?:(?:fi|done|esac)\b)?\s*', '', text)
                        closed = closed or cut in (')', '}') or after != text.lstrip()  # a closer came first
                        if after:
                            if closed:
                                skip = len(text) - len(after)
                                writes['group', at] = writes_file('cat ' + after, 'cat ' + plain[slice(*spans[j])][skip:])
                            break
                return writes['group', at]

            for m in ops:
                at = bisect.bisect_right(starts, m.start()) - 1
                if writes_in(at):
                    return writes_in(at)
                if feeds_cat(at) and writes_in(feeds_cat(at)):
                    return writes_in(feeds_cat(at))  # cat <<EOF | tee file
                if group_writes(at):
                    return group_writes(at)
    return ''


def removal_reason(name, args):
    targets = [x.strip('\'"') for x in args]
    if name == 'rm' and any('$' in x or '`' in x for x in targets):
        return RM_REASON
    targets = [x.rstrip(');}`') for x in targets]  # (rm -rf /tmp), $(rm ...), `rm ...`, { rm ...; }
    paths = [posixpath.normpath(re.sub(r'^/+', '/', x)) for x in targets if x and not x.startswith('-')]
    if name == 'rmdir' and any(RMDIR_CWD.fullmatch(x) for x in paths):
        return RMDIR_CWD_REASON
    if any(ROOT_LEVEL.fullmatch(x) for x in paths):
        return ROOT_LEVEL_REASON
    return None


def shell_script(words, at):
    """(index of the -c script word of the shell at words[at] (sh -c S, bash -lc S, bash -o pipefail -e -c S) or None, the
    index where its options end): a shell name before that index is the value of an option, not another shell."""
    has_c, i = False, at + 1
    while i < len(words):
        word = words[i]
        if word in SHELL_VALUED:
            i += 2
        elif word == '--':
            i += 1
            break
        elif word[:1] in '-+' and len(word) > 1:
            has_c = has_c or (word[0] == '-' and word[1] != '-' and 'c' in word)
            i += 1
        else:
            break
    return (i if has_c and i < len(words) else None), i


PAREN_OR_CASE = re.compile(r'[()]|(?<![\w$-])(?:case|esac)(?=$|[\s;&|()`<>])')


def closing(shown, at):
    """(index after the parenthesis that closes the one at `at`, whether there is one). The ) that ends a case pattern
    (`case a in a) pkill x;; esac`) closes nothing. One pass: the case and esac words are found as the parentheses are."""
    depth, cases = 0, []  # cases: the depth at which each open case sits
    for m in PAREN_OR_CASE.finditer(shown, at):
        token = m.group(0)
        if token == '(':
            depth += 1
        elif token == ')':
            if cases and cases[-1] == depth:
                continue
            depth -= 1
            if depth == 0:
                return m.end(), True
        elif not command_position(shown, m.start(), CASE_ENDERS if token == 'esac' else ()):
            continue  # `echo esac`, `sudo case`: a word, not the keyword
        elif token == 'case':
            cases.append(depth)
        elif cases and cases[-1] == depth:
            cases.pop()
    return len(shown), False


def substitutions(shown):
    """(start, end, body start, body end, kind) of each outermost command substitution in the masked text: `$( ... )` (also
    `$(( ... ))`), a process substitution `<( ... )` or `>( ... )` (parentheses balanced), or a backtick pair; kind is its first
    character. What runs inside is a command of its own."""
    found, i, n = [], 0, len(shown)
    while i < n:
        if shown.startswith(('$(', '<(', '>('), i):
            j, closed = closing(shown, i + 1)
            found.append((i, j, i + 2, j - 1 if closed else j, shown[i]))
            i = j
        elif shown[i] == '`' and shown.find('`', i + 1) > 0:
            j = shown.find('`', i + 1) + 1
            found.append((i, j, i + 1, j - 1, '`'))
            i = j
        else:
            i += 1
    return found


def blank_substitutions(shown, kinds='<>$`', keep=()):
    """The substitutions blanked: a process substitution to spaces (it is no word), the others to underscores (what
    runs inside is not this command's own). `kinds` says which: '<>' leaves `$( ... )` and backticks as they are. A
    substitution that holds one of the positions in `keep` (sorted) is left as it is."""
    out, last = [], 0
    for start, end, _, _, kind in substitutions(shown):
        held = bisect.bisect_left(keep, start)
        if held < len(keep) and keep[held] < end:
            continue
        if kind not in kinds:
            continue
        fill = (' ' if kind in '<>' else '_') * (end - start)
        out += [shown[last:start], fill]
        last = end
    out.append(shown[last:])
    return ''.join(out)


def blank_below(shown, level):
    """The substitutions nested `level` deep or more blanked (0: every one, 1: only those inside another), so a command
    in a substitution is read with its own substitutions blanked at each depth."""
    if level == 0:
        return blank_substitutions(shown)
    out, last = [], 0
    for _, _, start, end, _ in substitutions(shown):
        out += [shown[last:start], blank_below(shown[start:end], level - 1)]
        last = end
    out.append(shown[last:])
    return ''.join(out)


def waited(shown):
    """A `wait` comes after the last background `&` (not one of `&&` or of a redirection)."""
    shown = FD_REDIRECT.sub(' ', shown)
    last = max((m.start() for m in re.finditer(r'(?<!&)&(?!&)', shown)), default=-1)
    return any(m.start() + m.group().rfind('wait') > last for m in WAIT_WORD.finditer(shown))


def has_detach(shown):
    """A single & that sends a command to the background (not &&, &>, >&, <&, |&), or nohup, setsid or disown."""
    shown = blank_substitutions(shown, '$`')  # not a process substitution: `cat <(make &)` leaves make running
    shown = ''.join(' ' if inside else ch for ch, inside in zip(shown, in_arithmetic(shown)[0]))  # (( a & 1 )) is no job
    return bool(DETACH_WORD.search(shown)) or re.search(r'(?<![&>|<\\])&(?![&>])', shown) is not None


def sleep_loops(shown):
    """The text of each until/while loop that sleeps, from its word to the `; done` that closes it (past those of the loops
    inside it) or the end. The opens, ends and sleeps are found once, so a command with thousands of loops stays linear."""
    closes, opened = {}, []
    ends = [m.start() for m in LOOP_END.finditer(shown)]
    for at, is_open in sorted([(m.start(1), True) for m in LOOP_OPEN.finditer(shown)]
                              + [(m.start(), False) for m in LOOP_END.finditer(shown)]):
        if is_open:
            opened.append(at)
        elif opened:
            closes[opened.pop()] = at
    sleeps = [m.start() for m in SLEEP_WORD.finditer(shown)]
    loops, pos = [], 0
    while (m := LOOP_START.search(shown, pos)):
        start = m.start(1)
        k = bisect.bisect_right(ends, start)  # an unmatched loop ends at the first done after it
        end = closes[start] if start in closes else ends[k] if k < len(ends) else len(shown)
        pos = m.end()
        j = bisect.bisect_left(sleeps, start)
        if j < len(sleeps) and sleeps[j] + 5 <= end:
            loops.append(shown[start:end])
    return loops


def unbounded_loop(shown):
    """A loop that sleeps and has no deadline, process check or timeout of its own (one elsewhere in the command is no help)."""
    return 'sleep' in shown and any(not BOUNDED.search(loop) for loop in sleep_loops(shown))


def pipeline_heredocs(view, operators):
    """Returns has(a, b): whether a heredoc (one of the `operators`, their positions) sits in the pipeline around view[a:b],
    from the last ; & && || newline or backtick before it to the next one after it, so `cat <<E | osascript` and
    `osascript < <(cat <<E` share one and a heredoc on an earlier line does not. The breaks are found once, so a long
    command stays linear."""
    breaks = [0] + [m.end() for m in PIPELINE_END.finditer(view)]

    def has(a, b):
        start = breaks[bisect.bisect_right(breaks, a) - 1]
        end = breaks[bisect.bisect_right(breaks, b)] if bisect.bisect_right(breaks, b) < len(breaks) else len(view)
        i = bisect.bisect_left(operators, start)
        return i < len(operators) and operators[i] < end
    return has


class Frame:
    """A group open while group_heredocs reads: the word that closes it, whether a heredoc feeds all of it (`inherited`),
    whether one feeds its current pipeline (`piped`), whether one sits inside it (`saw`) and its first segment."""
    def __init__(self, closer, inherited, first):
        self.closer, self.inherited, self.first, self.piped, self.saw = closer, inherited, first, False, False


def group_heredocs(view, cuts, operators):
    """The indexes of the segments (of the `cuts` of `view`) a heredoc reaches through a group: the commands inside
    `{ osascript; } <<EOF`, `( ... ) <<EOF`, `if ...; fi <<EOF` and `while ...; done <<EOF` (redirects may stand between),
    and everything downstream of a group that holds one, `{ cat <<EOF; } 2>&1 | tr a b | osascript`. One pass over the
    separators and the compound-command words, with a stack of the groups open; each segment is looked at once."""
    fed, edges = set(), [0] * (len(cuts) + 2)

    def holds(a, b):
        i = bisect.bisect_left(operators, a)
        return i < len(operators) and operators[i] < b

    events = [(c.start(), c.end(), c.group(0), True) for c in cuts]
    events += [(m.start(), m.end(), m.group(0), False) for m in GROUP_WORDS.finditer(view) if command_position(view, m.start(), CASE_ENDERS if m.group(0) == 'esac' else ())]
    events.sort(key=lambda e: e[:2])
    stack, top, seg, mark = [], Frame('', False, 0), 0, 0
    for start, end, token, is_cut in events:
        if is_cut:  # a separator ends the segment `seg`, which runs from the last one
            if holds(mark, start):
                top.piped = top.saw = True
            if top.inherited or top.piped:
                fed.add(seg)
            seg, mark = seg + 1, end
        opens = CLOSERS if is_cut else COMPOUND_OPEN
        if token in opens:
            stack.append(top)
            top = Frame(opens[token], top.inherited or top.piped, seg)
        elif token == top.closer and stack:
            after = cuts[seg].start() if seg < len(cuts) else len(view)  # the redirects of the group, up to the next separator
            if holds(end, after):
                edges[top.first] += 1
                edges[seg] -= 1
            inner, top = top, stack.pop()
            if inner.saw:
                top.piped = top.saw = True  # what the group wrote feeds the rest of the pipeline
        elif is_cut and token not in ('|', '|&'):
            top.piped = False  # a pipeline ends here
    if holds(mark, len(view)):
        top.piped = True
    if top.inherited or top.piped:
        fed.add(seg)
    running = 0
    for i, step in enumerate(edges):
        running += step
        if running > 0:
            fed.add(i)
    return fed


class Whole:
    """The command a substitution sits in, heredoc bodies and all (a substitution's own text has none). What is asked of the
    whole text is answered once, however many substitutions ask."""
    def __init__(self, text):
        self.text, self.found = text, {}

    def has(self, pattern):
        if pattern not in self.found:
            self.found[pattern] = bool(pattern.search(self.text))
        return self.found[pattern]


def judge(command, background, watch, bounded=False, depth=0, inside=False, whole=None):
    """(rank, reason) for each way the command is denied; rank is PROMPT, KILL, DETACH or LOOP. `watch`: also judge what
    leaves nothing to wake the agent; `bounded`: a timeout runs this command, so its loops have a deadline; `inside`: the
    text is the body of a substitution, whose waiting is judged with the command around it; `whole`: the command it sits in,
    heredoc bodies and all (a substitution's text has none)."""
    if depth > MAX_DEPTH:
        yield PROMPT, NEST_REASON
        return
    whole = whole or Whole(command)
    text, shown = logical(command)
    for _, _, start, end, _ in substitutions(shown):  # what runs inside a substitution is a command of its own
        yield from judge(text[start:end], background, watch, bounded, depth + 1, True, whole)
    # the words after a substitution or a glob group stay with their command (rm -rf $(x) /tmp, rm -rf !(keep) /tmp)
    view = unglob(blank_substitutions(shown))
    operators = [m.start() for m in HEREDOC.finditer(shown)]
    heredoc_in = pipeline_heredocs(shown, operators)
    spans, cuts = segments(view)
    grouped = group_heredocs(view, cuts, operators)
    for k, (a, b) in enumerate(spans):
        seg, seg_shown = text[a:b], view[a:b]
        name, chain, words = stage(seg, seg_shown)
        args = words[1:]
        if name == 'sfltool':
            yield PROMPT, SFLTOOL_REASON
        elif name == 'osascript':
            if OSASCRIPT.search(seg) or ((heredoc_in(a, b) or k in grouped) and whole.has(OSASCRIPT)):  # a heredoc body is not in the text
                yield PROMPT, OSASCRIPT_REASON
        elif name in ('rm', 'rmdir'):
            reason = removal_reason(name, args)
            if reason:
                yield PROMPT, reason
        elif watch and name == 'pkill' and any(FULL_FLAG.match(w) for w in args):
            yield KILL, KILL_REASON
        shells = [i for i, w in enumerate(words) if os.path.basename(w) in SHELLS and not ASSIGN.match(w)]
        upto = 0
        for shell in shells:  # not only the first: `docker run -e SHELL=/bin/sh img sh -c ...`
            if shell < upto:
                continue  # an argument of a shell option (sh -o sh -c S), already read with that shell
            script, upto = shell_script(words, shell)
            if script and name not in NOT_RUN:
                yield from script_reasons(words[script])
                yield from judge(words[script], background, watch, bounded or 'timeout' in chain or 'gtimeout' in chain,
                                 depth + 1)
        if shells and name not in NOT_RUN and any(w.startswith('-') and not w.startswith('--') and 'c' in w for w in words[shells[0] + 1:]):
            # an rm with a run-time word anywhere in a script string (not only a parsed one); a script may span lines: then
            # the whole command, searched once
            found = whole.has(RM_RUNTIME) if '\n' in whole.text else RM_RUNTIME.search(seg)
            if found:
                yield PROMPT, RM_REASON
    if watch and not inside:
        if background and has_detach(shown) and (DISOWN_WORD.search(shown) or not waited(shown)):
            yield DETACH, DETACH_REASON
        if not bounded and unbounded_loop(shown):
            yield LOOP, LOOP_REASON


def script_reasons(script):
    """What the command's own checks say about the script of a shell -c: a heredoc written to a file, a glob before `..`."""
    kind = file_heredoc(script)
    if kind:
        yield PROMPT, APPEND_REASON if kind == 'append' else REASON
    if glob_before_dotdot(script):
        yield PROMPT, GLOB_REASON


def decide(command, background):
    """The reason to deny the command, else None."""
    kind = file_heredoc(command)
    if kind:
        return APPEND_REASON if kind == 'append' else REASON
    if MAKE_DOLLAR.search(command):
        return MAKE_REASON
    if ZSH_FLAG.search(command):
        return ZSH_FLAG_REASON
    if glob_before_dotdot(command):
        return GLOB_REASON
    best = None
    for rank, reason in judge(command, background, len(command) <= MAX_JUDGED):
        if best is None or rank < best[0]:
            best = rank, reason
        if rank == PROMPT:
            break
    return best[1] if best else None


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or event.get('tool_name') != 'Bash':
        return 0
    tool_input = event.get('tool_input')
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get('command'), str):
        return 0
    reason = decide(tool_input['command'], tool_input.get('run_in_background') is True)
    if reason:
        json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                          'permissionDecisionReason': reason}}, sys.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
