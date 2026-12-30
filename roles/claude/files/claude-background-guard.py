#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stop Bash commands that leave an agent with nothing to wake it.

An agent that ends its turn on a background job is woken only by the harness's notice that a tracked job ended. Three
shapes of command look like waiting and never wake anyone (Gym Swim idled 30 minutes on both, 2026-12-15):

1. A command that detaches inside a call that is already a background job: `( gmake gate > gate.log; echo EXIT >> gate.log
   ) > /dev/null 2>&1 &`, `nohup`, `setsid`, `disown`. The call finishes at once and the harness sends "completed, exit 0"
   for the launcher shell, which reads like the job finishing; the real job runs on with no notice when it ends. With
   run_in_background true the call itself is the job: drop the `&`. A `wait` in the command (parallel parts, then wait)
   keeps it a tracked job, so it passes.
2. A wait loop with no deadline, `until grep -q MARK log; do sleep 5; done`: if the marker never comes (a rerun truncated
   the log, the producer died, the pattern is wrong) it runs forever and nothing ever wakes the agent. Give the loop a
   deadline, or use `agent-wait`, which ends on a timeout and when its producer is gone. A command that uses
   `timeout`, `SECONDS`, `date +%s`, `deadline` or `kill -0` inside the loop counts as bounded.
3. `pkill -f PATTERN`, which kills your own watchers and other sessions' jobs that match: stop a job with TaskStop or its pid.

It only ever denies, with the rewrite to use; quoted text, comments and heredoc bodies that merely mention such a command
pass untouched. A detached job in a foreground call is not denied here: the Stop hook (agent-handoff stop) catches a turn
that ends with nothing to wake it.
"""
import json
import re
import sys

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
SLEEP_LOOP = re.compile(r'(?:^|[;&|(){}\n"\'])\s*((?:until|while)\b(?:(?![;\n]\s*done\b).)*?\bsleep\b(?:(?![;\n]\s*done\b).)*)',
                        re.S)
SHELL_C_ARG = re.compile(r'\b(?:ba|z|da|k)?sh\s+(?:-[a-z]+\s+)*-[a-z]*c\s+(?:\'([^\']*)\'|"((?:[^"\\]|\\[\s\S])*)")')
WRAPPERS = {'sudo', 'env', 'command', 'exec', 'nice', 'time', 'nohup', 'setsid', 'doas', 'ionice', 'stdbuf'}
FULL_FLAG = re.compile(r'^-(?:[a-zA-Z]*f[a-zA-Z]*|-full)$')
KILL_REASON = ('`pkill -f` matches every command line that contains the pattern: your own watchers and other sessions\' jobs '
               'too (a `pkill -f \'gmake gate\'` killed Gym Swim\'s waiter). Stop a background job you started with TaskStop, '
               'or kill the one pid you recorded (`kill PID`).')
SEPARATORS = re.compile(r'[;|(){}\n]|(?<![<>])&(?!>)')  # not the & of 2>&1, >&2 or &>file
BACKTICK = re.compile(r'`[^`]*`')
WAIT_WORD = re.compile(r'(?:^|[;&|(){}\n])\s*wait(?=[\s;&|(){}<>]|$)')
REDIRECT = re.compile(r'\d{0,3}[<>]&\d{0,3}-?|&>>?')  # 2>&1 and &> are not command separators
DETACH_WORD = re.compile(r'(?:^|[;&|(){}\n])\s*(?:nohup|setsid|disown)\b')
HEREDOC = re.compile(r'(?<!<)<<(?!<)-?\s*(?:\'([^\']+)\'|"([^"]+)"|\\?([A-Za-z_][A-Za-z0-9_]*))')


def masked(command):
    """The command with quoted text, comments and heredoc bodies blanked to '_' (same length, newlines kept)."""
    out, quote, pending = [], '', []
    for line in command.split('\n'):
        if pending:
            word, strip = pending[0]
            out.append('_' * len(line))
            if (line.strip() if strip else line.rstrip('\r')) == word:
                pending.pop(0)
            continue
        res, i = [], 0
        while i < len(line):
            ch = line[i]
            if quote:
                if ch == '\\' and quote == '"' and i + 1 < len(line):
                    res.append('__')
                    i += 2
                    continue
                if ch == quote:
                    quote = ''
                res.append('_')
            elif ch == '\\' and i + 1 < len(line):
                res.append('__')
                i += 2
                continue
            elif ch in '\'"':
                quote = ch
                res.append('_')
            elif ch == '#' and (i == 0 or line[i - 1] in ' \t;&|('):
                res.append('_' * (len(line) - i))
                break
            else:
                res.append(ch)
            i += 1
        shown = ''.join(res)
        for m in HEREDOC.finditer(line):
            if shown[m.start()] == '<':
                pending.append((m.group(1) or m.group(2) or m.group(3), '<<-' in m.group(0)))
        out.append(shown)
    return '\n'.join(out)


def blank_substitutions(text):
    """$( ... ), $(( ... )) (parentheses balanced) and `...` blanked: what runs inside is not this command's own launch."""
    out, i = [], 0
    while i < len(text):
        if text.startswith('$(', i):
            depth, j = 0, i + 1
            while j < len(text):
                depth += (text[j] == '(') - (text[j] == ')')
                j += 1
                if depth == 0:
                    break
            out.append('_' * (j - i))
            i = j
        else:
            out.append(text[i])
            i += 1
    return BACKTICK.sub(lambda m: '_' * len(m.group(0)), ''.join(out))


def has_detach(shown):
    """A single & that sends a command to the background (not &&, &>, >&, <&, |&), or nohup, setsid or disown."""
    shown = blank_substitutions(shown)
    if DETACH_WORD.search(shown):
        return True
    return re.search(r'(?<![&>|<\\])&(?![&>])', shown) is not None


ARG_FLAGS = {  # options that take a separate value, per wrapper
    'sudo': {'-u', '-g', '-h', '-p', '-C', '-r', '-t', '-T', '-U'}, 'doas': {'-u', '-C'}, 'env': {'-u', '-C'},
    'nice': {'-n'}, 'ionice': {'-c', '-n', '-p'}, 'exec': {'-a'}, 'stdbuf': {'-i', '-o', '-e'}}


def command_word(words):
    """Index of the executable in a segment's words, past VAR=value, wrappers (sudo, env, nice, ...), their options and
    numbers; None when there is none. One pass."""
    k = 0
    while k < len(words):
        word = words[k]
        base = word.rsplit('/', 1)[-1]
        if '=' in word and not word.startswith('-'):
            k += 1
        elif base in WRAPPERS:
            k += 1
            while k < len(words) and (words[k].startswith('-') or words[k].isdigit()):
                k += 2 if words[k] in ARG_FLAGS.get(base, ()) else 1
        else:
            return k
    return None


def segment_words(segment):
    """The words of one command segment without redirections (`>f`, `2>&1`, `<in`, `>>f`) and their operands."""
    words = []
    raw = segment.replace('&>', '>').replace('>&', '>').replace('<&', '<').replace('>', ' > ').replace('<', ' < ').split()
    k = 0
    while k < len(raw):
        if raw[k] in ('>', '<'):
            if words and words[-1].isdigit():
                words.pop()  # the descriptor in `2>f`
            k += 1
            while k < len(raw) and raw[k] in ('>', '<'):
                k += 1  # `>>` and `<<`
            k += 1  # the operand
        else:
            words.append(raw[k])
            k += 1
    return words


def pkill_full(shown):
    """`pkill -f` / `pkill --full` as the command of a segment, alone or after a wrapper: token scan, linear."""
    for segment in SEPARATORS.split(shown):
        words = segment_words(segment)
        k = command_word(words)
        if k is not None and words[k].rsplit('/', 1)[-1] == 'pkill' and any(FULL_FLAG.match(w) for w in words[k + 1:]):
            return True
    return False


def unbounded_loop(shown):
    """A loop that sleeps and has no deadline, process check or timeout of its own (one elsewhere in the command is no help)."""
    return any(not BOUNDED.search(m.group(1)) for m in SLEEP_LOOP.finditer(shown))


def shell_scripts(command, shown):
    """(script, bounded) for each real `sh -c SCRIPT` in the command (not one inside quotes, a comment or a heredoc).

    bounded: `timeout` or `gtimeout` is a word of the same command segment before it (`timeout 30m sh -c "until ..."`)."""
    found = []
    for m in SHELL_C_ARG.finditer(command):
        if shown[m.start()] == '_':
            continue
        if m.group(1) is not None:
            script = m.group(1)
        else:
            script = re.sub(r'\\(\n|[\\"$`])', lambda e: '' if e.group(1) == '\n' else e.group(1), m.group(2))
        before = REDIRECT.sub(' ', shown[:m.start()])
        words = segment_words(SEPARATORS.split(before)[-1])
        k = command_word(words)
        found.append((masked(script), k is not None and words[k].rsplit('/', 1)[-1] in ('timeout', 'gtimeout')))
    return found


MAX_JUDGED = 20_000  # characters: a longer command is not judged, so the hook can never stall a tool call


def waited(text):
    """A `wait` comes after the last background `&` (not one of `&&` or of a redirection)."""
    text = REDIRECT.sub(' ', text)
    last = max((m.start() for m in re.finditer(r'(?<!&)&(?!&)', text)), default=-1)
    return any(m.start() + m.group().rfind('wait') > last for m in WAIT_WORD.finditer(text))


def decide(command, background):
    if len(command) > MAX_JUDGED:
        return None
    shown = masked(command)
    scripts = shell_scripts(command, shown)
    seen = [shown] + [script for script, _ in scripts]
    if any(pkill_full(t) for t in seen):
        return KILL_REASON
    if background and any(has_detach(t) and not waited(t) for t in seen):
        return DETACH_REASON
    if unbounded_loop(shown) or any(unbounded_loop(script) and not bounded for script, bounded in scripts):
        return LOOP_REASON
    return None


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
