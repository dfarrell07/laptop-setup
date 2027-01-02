#!/usr/bin/env python3
"""The Claude Code PreToolUse hook on Bash that denies commands which would make Claude Code ask a person, or leave an
agent with nothing to wake it (roles/claude/files/claude-bash-guard.py)."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / 'roles/claude/files/claude-bash-guard.py'

# The background subagent's command that raised a removal-check prompt in bypass mode (2026-11-22): the quoted
# heredoc's make syntax ($$( ...) made Claude Code unsure how the shell would read it.
INCIDENT = r"""B=/private/tmp/claude-501/ega216rev; cat > $B/test.mk <<'EOF'
SHELL := /bin/bash
t:
	rm -rf $(ANSIBLE_216_DIR) && mkdir -p $(ANSIBLE_216_DIR)
	expected=$$(ls -d $(ANSIBLE)/roles/*/ | wc -l) && \
	echo SANITY-WOULD-RUN $$PWD
EOF
cd /Users/dfarrell07/src/evpn/mac2-clones/ega-216 && ANSIBLE_HOME=$B/home make -f $B/test.mk t; echo rc=$?; git status --short"""


# The read-only command that raised a prompt on the Mac (2026-12-08), shortened: the `*/..` path was the trigger.
GLOB_INCIDENT = ("cd ~/src/mac-clones && sed -n '2330p' e2e.log | grep -oE '\"stdout\": \"[^\"]*\"'; "
                 "grep -nE 'failed_when|lookup' chk/ansible/molecule/*/../../roles/sim/tasks/vpc_rules.yml | head")


# A background subagent's command that waited 87 minutes on a removal-check prompt in bypass mode (2026-12-11),
# shortened: make's $$( in the body of a heredoc that feeds python3, with quoted text after the heredoc.
MAKE_INCIDENT = r"""cd ~/src/clones/fix && python3 -I - <<'EOF'
def sub(path, old, new):
    s=open(path).read(); assert s.count(old)==1,(path,old); open(path,'w').write(s.replace(old,new))
sub("rules.mk",'ANSIBLE_HOME="$$(mktemp -d)" python3 test/run.py','python3 test/run.py')
EOF
awk 'length>120' test/run.py | grep -c ANSIBLE_HOME; python3 test/run.py 2>&1 | tail -8"""

# The same subagent's previous command, which ran without a prompt: no $$( or $${ in it.
MAKE_INCIDENT_BEFORE = r"""cd ~/src/clones/fix && python3 -I - <<'EOF'
import re
def sub(path, old, new):
    s=open(path).read(); assert s.count(old)==1,(path,old); open(path,'w').write(s.replace(old,new))
sub("test/run.py",'''    "a": [" neighbor 10.44.44.1"]}''','''    "a": [" neighbor 10.44.44.1", " x"]}''')
EOF
grep -n "DX mode" plan.md | head -3; awk 'length>120' test/run.py | head -3"""

# Gym Swim, 2026-12-15 (shortened): a run_in_background call whose launcher detached, then a waiter on a marker in a log
# that the second start had truncated.
DETACHED_GATE = '( gmake gate > gate.log 2>&1; echo "GATE_EXIT $?" >> gate.log ) > /dev/null 2>&1 &'
MARKER_WAITER = 'until grep -q GATE_EXIT gate.log; do sleep 5; done; gmake gate > gate2.log 2>&1'


def run_hook(raw):
    """Run the hook as Claude Code does: JSON on stdin, python3 -I."""
    return subprocess.run([sys.executable, '-I', str(HOOK)], input=raw, capture_output=True, text=True)


def decide(command, tool='Bash', says='Write tool'):
    result = run_hook(json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': {'command': command}}))
    assert result.returncode == 0 and not result.stderr, result  # a crashed hook prints nothing: that is no pass
    if not result.stdout:
        return 'pass'
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['hookEventName'] == 'PreToolUse', output
    assert says in output['permissionDecisionReason'], output
    return output['permissionDecision']


def decide_bg(command, background=False, tool='Bash', says=None):
    event = {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': {'command': command}}
    if background:
        event['tool_input']['run_in_background'] = True
    result = run_hook(json.dumps(event))
    assert result.returncode == 0 and not result.stderr, result
    if not result.stdout:
        return 'pass'
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['hookEventName'] == 'PreToolUse', output
    if says:
        assert says in output['permissionDecisionReason'], output
    return output['permissionDecision']


class FileHeredocGuardTests(unittest.TestCase):
    def test_file_writing_heredocs_are_denied(self):
        for command in [INCIDENT,
                        "cat > notes.md <<'EOF'\nhi\nEOF",
                        "cat >> log.txt <<EOF\nhi\nEOF",
                        "cat <<'EOF' > /tmp/x.mk\nt:\nEOF",
                        "cat <<-EOF >| out\n\thi\nEOF",
                        'mkdir -p d && cat > d/f <<"EOF"\nx\nEOF',
                        "tee out.txt <<'EOF'\nhi\nEOF",
                        "tee -a out.txt <<'EOF' >/dev/null\nhi\nEOF",
                        "cat <<'EOF' | tee out.txt >/dev/null\nhi\nEOF",
                        "LC_ALL=C cat > f <<'EOF'\nx\nEOF",
                        "cat 1> f <<'EOF'\nx\nEOF",
                        "cat &> f <<'EOF'\nx\nEOF",
                        "cat <<\\EOF >f\nx\nEOF",
                        "cat <<EOF |& tee f\nx\nEOF",
                        "/bin/cat > f <<'EOF'\nx\nEOF",
                        "if true; then cat > f <<'EOF'\nx\nEOF\nfi",
                        "{ cat > f <<'EOF'\nx\nEOF\n}",
                        "tee -- f <<'EOF'\nx\nEOF",
                        "cat >\"$f\" <<'EOF'\nx\nEOF",
                        "git add -A; cat > a <<'A'\nx\nA\necho ok",
                        "> f cat <<'EOF'\nx\nEOF",
                        ">f cat <<'EOF'\nx\nEOF",
                        "(cat > f <<'EOF'\nx\nEOF\n)",
                        "cat > f <<'END-PY'\nx\nEND-PY",
                        "cat >f<<EOF\nx\nEOF",
                        "cat>f<<EOF\nx\nEOF",  # no space before the >
                        "( cat <<EOF ) > out\nx\nEOF",  # the group's redirect is the cat's
                        "{ cat <<EOF; } > out\nx\nEOF",
                        "if true; then cat <<EOF; fi > out\nx\nEOF",
                        "( cat <<EOF ) >> out\nx\nEOF",
                        "cat>>f<<EOF\nx\nEOF",
                        "cat <<EOF >& out.txt\nx\nEOF",
                        "env cat > f <<'EOF'\nx\nEOF",
                        "cat <<'EOF' > \"$B/test.mk\"\nx\nEOF",
                        "f() { cat > out <<'EOF'\nx\nEOF\n}",
                        "x=$((1<<2))\ncat > f <<'EOF'\nx\nEOF",  # a shift is not a heredoc
                        'echo "((" ; cat > f <<EOF\nx\nEOF',  # quoted parentheses are not arithmetic
                        "grep -c '((' x.sh; cat > f <<'EOF'\nx\nEOF",
                        "v=$((((a)+1))); cat > f <<'EOF'\nx\nEOF",
                        "cat <<EOF\r\nhi\r\nEOF\r\ncat > f <<X\r\ny\r\nX\r\n",  # CRLF: the delimiter is EOF\r
                        "python3 - <<'EOF'\fx\nprint(1)\nEOF\fx\ncat > f <<'Z'\nz\nZ",  # the whole word ends it
                        "echo ${x//((/}; cat > f <<EOF\nx\nEOF",  # only a (( closed by )) is arithmetic
                        "out=$((cd . && cat > f <<EOF\nx\nEOF\n) )",  # $((cmd) ) is a command substitution
                        "for((i=0;i<1<<2;i++)); do :; done\ncat > f <<EOF\nx\nEOF",
                        "diff <((sort a) ) b; cat > f <<EOF\nx\nEOF",
                        'echo "$((1<<2))"\ncat > f <<\'EOF\'\nx\nEOF',  # arithmetic still expands in "..."
                        "n=$(basename $(pwd)); echo $((1<<2))\ncat > f <<'EOF'\nx\nEOF",
                        # the delimiter is the whole word with its quotes and backslashes removed
                        'cat <<E"OF"\nx\nEOF\ncat > f <<Z\nz\nZ',
                        "cat <<E'OF'\nx\nEOF\ncat > f <<Z\nz\nZ",
                        "cat <<E\\OF\nx\nEOF\ncat > f <<Z\nz\nZ",
                        "cat <<'E'\"F\"\nx\nEF\ncat > f <<Z\nz\nZ",
                        "git commit -F - <<$'EOF'\nmsg\nEOF\ncat > f <<Z\nz\nZ",
                        'cat <<"E\\"F"\nx\nE"F\ncat > f <<Z\nz\nZ']:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'deny')

    def test_heredocs_that_feed_a_program_or_need_root_pass(self):
        for command in ["git commit -s -F - <<'EOF'\nSubject\nEOF",
                        "python3 - <<'EOF'\nprint(1)\nEOF",
                        "cat <<'EOF' | kubectl apply -f -\nkind: x\nEOF",
                        "cat <<'EOF'\nprinted\nEOF",
                        "cat <<'EOF' >/dev/null\nx\nEOF",
                        "cat <<'EOF' >&2\nx\nEOF",
                        "( cat <<EOF ) | grep x\nx\nEOF",
                        "( cat <<EOF ) > /dev/null\nx\nEOF",
                        "( cat <<EOF >/dev/null ) > out\nx\nEOF",
                        "( python3 - <<EOF ) > out\nprint(1)\nEOF",
                        "cat <<EOF; >out\nx\nEOF",  # no closer: the redirect is the next command's, not the group's
                        "cat <<EOF && 1password-cli > out\nx\nEOF",
                        "cat <<'EOF' | sudo tee /etc/x >/dev/null\nx\nEOF",
                        "sudo tee /etc/x <<'EOF'\nx\nEOF",
                        "gh pr create --body-file - <<'EOF'\nbody\nEOF",
                        "python3 script.py > out.txt",
                        "cat a > b",
                        "echo '<<EOF' > f",
                        # a body or quoted text that only mentions a file-writing heredoc
                        "git commit -F - <<'EOF'\nUse cat > f <<EOF no more\nEOF",
                        "ssh host bash -s <<'O'\ncat > /etc/x <<'I'\nx\nI\nO",
                        'echo "a; cat > f <<EOF"',
                        "git commit -m 'x; cat > f <<EOF'",
                        "tee out <<<x",
                        'cat <<<"hello" > out',
                        "echo $((1<<3)) > n",
                        "cat <<'EOF' 2>err.log\nx\nEOF",
                        "cat <<'EOF' || echo failed > f\nx\nEOF",
                        "cat <<'EOF' ; tee log.txt | grep foo\nhi\nEOF",
                        "git apply <<'EOF'\n+cat > /tmp/gen.mk <<'GEN'\nEOF",
                        'git commit -m "Hook\n\ncat > f <<EOF is denied now"',
                        "gh pr create --body 'Agents wrote\ncat > test.mk <<EOF\nbefore'",
                        "python3 - <<'END-PY'\ncat > f <<X\nEND-PY",
                        "cat <<EOF > >(wc -l)\nx\nEOF",
                        "cat <<EOF >(wc -l)\nx\nEOF",
                        "ls  # e.g.; cat > f <<EOF",
                        "echo it\\'s; cat <<'EOF'\nx\nEOF",
                        "cat <<EOF | tee >(sha256sum) >/dev/null\nx\nEOF",
                        "tee >(wc -l) <<EOF\nx\nEOF",
                        "cat <<EOF | tee 2>/dev/null\nx\nEOF",
                        "cat <<EOF | tee 1>&2\nx\nEOF",
                        "cat <<EOF > \"/dev/null\"\nx\nEOF",
                        "tee '/dev/null' <<EOF\nx\nEOF",
                        "cat <<EOF >&2\nx\nEOF",
                        'git commit -m "$(cat <<\'EOF\'\nSay "hi\ncat > f <<X\nEOF\n)"',
                        "echo \"((\" ; git commit -F - <<'EOF'\nmsg\ncat > f <<X\nEOF",
                        "(cd /x && (ls)); tee out <<< $((1<<2))",
                        # bash ends lines only at \n: a \r or \f does not end a body
                        "git commit -F - <<'EOF'\nline\r\nEOF\r\ncat > f <<X\nEOF",
                        "python3 - <<'EOF'\nx = 1\x0cEOF\ncat > f <<X\ny\nX\nEOF",
                        "git commit -F - <<E\"OF\"\ncat > f <<X\nEOF"]:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')

    def test_make_dollar_is_denied_whatever_runs_it(self):
        # Each of these raised the removal-check prompt on 2.1.345 in bypass mode, except the last three, kept as
        # cheap shapes of the same text
        for command in [MAKE_INCIDENT,
                        "python3 -I - <<'EOF'\ns = 'X=$${HOME}'\nEOF\nawk 'length>1' /dev/null",
                        "python3 -I - <<< 's=\"$$(x)\"; print(s)' | awk 'length>1'",
                        "python3 -I -c 'print(\"$$(x)\")' | awk 'length>1'",
                        "printf '%s $$(b)' x | wc -c",
                        "echo 'a $$(b)' | awk 'length>1'",
                        "echo 'a $${HOME}' | awk 'length>1'",
                        "bash -s <<'EOF'\nd=$$(date)\nEOF",
                        "ssh host sh -s <<'EOF'\necho $${X}\nEOF",
                        'git commit -F - <<"EOF"\nEscape it as $$(VAR)\nEOF']:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command, says="Keep make's $$("), 'deny')

    def test_file_heredoc_with_make_dollar_names_the_write_tool(self):
        self.assertEqual(decide(INCIDENT, says='not a Bash heredoc'), 'deny')  # the file-heredoc reason wins

    def test_other_dollars_pass(self):
        for command in [MAKE_INCIDENT_BEFORE,
                        "python3 -I - <<'EOF'\ns = 'X=\"$(date)\"'\nEOF\nawk 'length>1' /dev/null",
                        "python3 -I - <<'EOF'\ns = 'X=`date`'\nEOF\nawk 'length>1' /dev/null",
                        "echo 'a $$HOME' | awk 'length>1'",
                        'echo "pid $$ at $(date) in ${HOME}"',
                        "grep -n '\\$\\$(' Makefile",
                        'echo $((1 + 2))']:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')

    def test_glob_before_dotdot_is_denied(self):
        for command in [GLOB_INCIDENT,
                        'ls /a/molecule/*/../..',
                        'cat a/*/../b',
                        'cat a/?/../b',
                        'cat a/[ab]/../b',
                        'cat a/x*/y/../b',
                        'ls */..; echo ok',
                        'x=$(ls d/*/..)',
                        'x=`ls d/*/..`',
                        'cat ${d}/*/../b',
                        'cat "$HOME"/a/*/../b',
                        "python3 - <<'EOF'\nx\nEOF\nls a/*/.."]:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command, says='glob before'), 'deny')

    def test_other_globs_and_dotdots_pass(self):
        for command in ['grep x roles/*/tasks/main.yml',
                        'cat ../*.log',
                        'cat a/../b/*.yml',
                        'ls *; cd ..',
                        'ls a/* ../b',
                        "grep -E 'a.*/../b' notes",  # quoted: the shell expands nothing
                        'echo "see */.. here"',
                        'ls # not a/*/..',
                        'cat a*/..hidden',
                        'git log main..feature -- src/*',
                        "git commit -F - <<'EOF'\nDrop a/*/.. paths\nEOF",
                        '[ -d x ] && cd x/..',
                        'cd ${0%/*}/../lib',
                        'ls ${dirs[0]}/../lib',
                        'root="$(cd "${0%/*}/../lib" && pwd)"']:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')

    def test_long_arguments_stay_fast(self):
        start = time.monotonic()
        self.assertEqual(decide("python3 - --arg '" + 'x' * 60000 + "' <<EOF\nx\nEOF"), 'pass')
        self.assertLess(time.monotonic() - start, 3)  # was 15 s+: the function-header regex retried every offset
        start = time.monotonic()
        self.assertEqual(decide('echo ' + '"a<<b" ' * 8000), 'pass')
        self.assertLess(time.monotonic() - start, 3)  # was about 40 s: each string was scanned to the end of the line
        start = time.monotonic()
        self.assertEqual(decide('ls ' + '*' * 60000), 'pass')
        self.assertLess(time.monotonic() - start, 3)
        for command in ['sudo ' * 100000 + 'ls', "bash -c '" + 'rm ' * 50000 + "'",
                        "osascript <<EOF\nx\nEOF\n" * 3000, "bash -c 'x'\n" * 9000, 'if ' * 100000, 'nohup x & ' * 20000,
                        ' '.join(['x <<E'] * 12000), ' & '.join(['x <<E'] * 12000), '; '.join(['cat <<E'] * 12000),
                        ' | '.join(['cat <<E'] * 12000) + ' | tee f', 'until a; ' * 4000 + 'done; sleep 1',
                        'while x; ' * 4000 + 'done; sleep 1', '"$(<<a ' * 8000,
                        '$A ' * 6000 + 'pkill -f x', '${A:-} ' * 3000 + 'sudo ls']:  # each was quadratic: 1 to 80 s
            start = time.monotonic()
            decide(command, says='')
            self.assertLess(time.monotonic() - start, 3, command[:30])

    def test_options_and_newlines_stay_fast(self):
        # Found in cloud review: each of these took 3 to 8 s (the option patterns and the \s* after a class holding \n).
        for command, background in [('command -' + 'v' * 40000 + ' x', False), ('sh -o ' * 8000, False),
                                    ('\n' * 19900 + 'wait', True), ('\n' * 19900 + 'nohup x', True),
                                    ('until a; ' + '\n' * 19900 + 'done', True)]:
            start = time.monotonic()
            decide_bg(command, background)
            self.assertLess(time.monotonic() - start, 1.5, command[:20])

    def test_a_wait_after_do_then_or_a_bang_waits_for_the_background_jobs(self):
        self.assertEqual(decide_bg('make a & p1=$!; make b & p2=$!; for p in $p1 $p2; do wait "$p" || rc=1; done', True), 'pass')
        self.assertEqual(decide_bg('make a & if true; then wait; fi', True), 'pass')
        self.assertEqual(decide_bg('make a & ! wait $!', True), 'pass')
        self.assertEqual(decide_bg('make a & echo wait', True, says='background'), 'deny')

    def test_a_later_line_with_a_dollar_does_not_make_a_literal_rm_run_time(self):
        self.assertEqual(decide("bash -c 'make x'\nrm -f /home/u/a\nls $HOME"), 'pass')
        # known limit: a quoted or heredoc line that merely starts with `rm ... $` still denies (safe side; the hint names the rewrite)
        self.assertEqual(decide("bash -c 'x'\nrm -f $D", says='literal absolute'), 'deny')

    def test_a_line_continuation_inside_a_script_string_still_joins_the_rm_to_its_variable(self):
        for command in ["bash -c 'rm -f \\\n $x'", "bash -c 'rm -f \\\n\"$(ls)\"'", "podman run img sh -c 'ls\nrm -rf \\\n$D'"]:
            self.assertEqual(decide(command, says='literal absolute'), 'deny', command)

    def test_backslash_line_continuations_do_not_bypass_heredoc_guard(self):
        for command in ["cat \\\n> f <<'EOF'\nhello\nEOF",
                        "cat > \\\nf <<'EOF'\nhello\nEOF",
                        "tee \\\nout.txt <<EOF\nhello\nEOF"]:
            with self.subTest(command=command):
                self.assertEqual(decide(command, says='not a Bash heredoc'), 'deny')
        # A trailing backslash inside single quotes or a comment is not a line continuation
        self.assertEqual(decide("echo 'cat \\\n> f <<EOF'"), 'pass')
        self.assertEqual(decide("# cat \\\necho ok"), 'pass')

    def test_os_prompt_commands_are_denied(self):
        cases = [('sfltool', 'sfltool dumpbtm'), ('sfltool', 'cd x && sfltool dumpbtm | head'),
                 ('sfltool', 'sudo sfltool resetbtm'),
                 ('osascript', "osascript -e 'tell application \"System Events\" to get name of every process'"),
                 ('osascript', "osascript -e 'tell app \"Finder\" to activate'"),
                 ('osascript', "osascript -l JavaScript -e 'Application(\"Safari\").windows()'"),
                 ('literal absolute', 'rm -rf "$D"'), ('literal absolute', 'rm -f $(ls)'),
                 ('literal absolute', 'cd x; rm -rf $W/out'), ('literal absolute', 'bash -c "rm -rf $W"'),
                 ('literal absolute', "sh -c 'cd x; rm -rf $W'"),
                 ('literal absolute', 'bash -lc "rm -rf $W"'), ('literal absolute', "sh -ec 'rm -rf $W'"),
                 ('literal absolute', 'sudo -n rm -rf $W'), ('literal absolute', 'sudo -u root rm $W'),
                 ('literal absolute', 'sudo bash -c "rm -rf $W"'), ('literal absolute', 'env X=1 rm -f "$W"'),
                 ('literal absolute', "bash -c '\nrm -rf $D\n'"), ('literal absolute', 'sudo bash -c "\n  set -e\n  rm -f $F\n"'),
                 ('literal absolute', "podman run --rm img sh -c 'rm -rf $D/*'"), ('literal absolute', "podman exec c sh -c 'rm $x'"),
                 ('sfltool', 'sudo -n sfltool dumpbtm'),
                 ('osascript', "osascript <<EOF\ntell application \"Finder\" to activate\nEOF"),
                 ('osascript', "osascript -l JavaScript <<'EOF'\nApplication('Safari').windows()\nEOF")]
        for says, command in cases:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command, says=says), 'deny')

    def test_other_uses_of_those_commands_pass(self):
        for command in ['echo sfltool', 'man sfltool', "osascript -e 'display notification \"done\"'",
                        'rm -rf /home/u/tmp/t/a', 'rm -f result.txt', 'bash -c "echo $HOME"', 'bash -c "rm -rf /a/b"',
                        'echo rm $x', 'ls $HOME', "grep 'tell application' notes.md",
                        "bash -c 'git rm $x'", "bash -c 'echo rm $x'", 'rm -v /a/b >> "$LOG"', 'rm -f /a/b 2>"$ERR"',
                        "osascript -e 'display notification \"tell apple\"'",
                        'rm -f /home/u/a  # then $HOME', 'rm /a/b # $x', 'env X=$Y rm /a/b', 'sudo -n rm -f /a/b',
                        'bash -o pipefail -c "echo $HOME"', 'bash script.sh $X', 'sh -c "rm -rf /a/b; echo $x"',
                        "osascript -l JavaScript -e 'var a = Application.currentApplication(); "
                        "a.includeStandardAdditions = true; a.displayNotification(\"x\")'",
                        "osascript <<EOF\ndisplay notification \"done\"\nEOF"]:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')

    def test_zsh_parameter_flags_are_denied(self):
        # Each is a command that made Claude Code's removal check ask a person (120 s timeout, nothing ran) in the
        # 2026-12-25 prompt audit, shortened; the rest are cheap shapes of the same text.
        for command in ['for l in ${(z)h}; do echo $l; done',
                        'for k in ${(k)old}; do echo $k; done',
                        'for m in ${(f)maps}; do echo $m; done',
                        'for q in ${(s:,:)${p#*:}}; do echo $q; done',
                        'echo ${(j:,:)arr}', 'echo ${(kv)map}', 'echo ${(@)arr}', 'x=${(P)name}',
                        "echo '${(z)h}' | awk 'length>1'",  # quoted text is read the same way, as with $$(
                        'echo ${(@f)"$(ls)"}', 'for p in ${(s/ /)line}; do :; done',
                        'echo ${(s:,:)${p#*:}}',
                        'echo ${(%):-%n}', 'echo "${(%):-%x}"', 'echo ${(P)#name}',
                        'echo ${(s.(.)x}', 'echo ${(s:):)x}',  # a separator with an unbalanced parenthesis
                        'echo ${(' + 'j:,:' * 12 + ')arr}']:  # a flag group over 24 characters
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command, says='zsh parameter-expansion flags'), 'deny')

    def test_plain_parameter_expansions_pass(self):
        for command in ['echo ${x}', 'echo ${x#a}', 'echo ${x%b}', 'echo ${x:-d}', 'echo ${#arr[@]}', 'echo ${arr[@]}',
                        'echo "${x//a/b}"', 'echo $(date)', 'echo $((1 + 2))', 'echo $(( (1 + 2) * 3 ))',
                        'grep -n "^(" f',
                        # JavaScript template literals: no zsh name follows the closing parenthesis
                        "node -e 'console.log(`${(a+b)}`)'",
                        "node -e 'console.log(`${(x || 0).toFixed(2)}`)'",
                        'echo ${arr[(i)foo]}']:  # subscript flags: not known to prompt
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')
        start = time.monotonic()
        self.assertEqual(decide('echo ' + '${(' * 20000), 'pass')  # a run of openers is scanned once
        self.assertLess(time.monotonic() - start, 3)

    def test_zsh_flag_reason_names_the_file_routes(self):
        for says in ['git commit -F FILE', 'body-file FILE', 'Grep tool']:
            self.assertEqual(decide('echo ${(z)x}', says=says), 'deny')

    def test_rmdir_of_the_working_directory_is_denied(self):
        for command in ['rmdir .', 'rmdir ./', 'rmdir ..', 'rmdir -p .', 'cd x && rmdir .', 'sudo rmdir .',
                        'rmdir a . b', 'rmdir ./.', 'rmdir .//', 'rmdir ../..', 'rmdir ../.', 'rmdir "."', 'rmdir a/..',
                        'rmdir ././', '(rmdir ..)', 'x=$(rmdir ..)', '`rmdir .`']:
            with self.subTest(command=command):
                self.assertEqual(decide(command, says='working directory'), 'deny')

    def test_root_level_removals_are_denied(self):
        # The agent that probed the guard with a path nobody has asked 2026-12-16 (5cfeb1a5), and its neighbours.
        for command in ['rm -rf /nonexistent-guard', 'rm /foo', 'rm -f /tmp', 'rm -rf /tmp/', 'rm -rf /*', 'rm -rf /',
                        'rmdir /nonexistent', 'sudo rm -rf /home', 'cd x; rm -rf "/var"', 'env X=1 rm -f /opt/',
                        'rm -rf /a/b /c', 'rm -rf -- /srv',
                        # normalised first: these all name the root or a root-level path
                        'rm -rf //', 'rm -rf ///', 'rmdir //', 'rm -rf /tmp/..', 'rm -rf /usr/../', 'rm -rf /tmp/../tmp',
                        'rm -rf /.', 'rm -rf //tmp',
                        '$(rm -rf /tmp/..)', '(rm -rf /tmp/x/..)', 'echo hi\nrm -rf /tmp', "x='a\nb'\nrm -rf /tmp",
                        'rm -rf "/tmp"', "rm -rf '/tmp'", 'rm -rf "/My Dir"', 'rm -rf /My\\ Dir',
                        'rm -rf /tmp "',  # an unbalanced quote falls back to splitting on whitespace
                        # a command word the masked words do not show
                        '(rm -rf /tmp)', 'x=$(rm -rf /tmp)', '`rm -rf /tmp`','\\rm -rf /tmp', '{ rm -rf /tmp; }',
                        'nice rm -rf /tmp', 'nice -n 5 rm -rf /tmp', 'nohup rm -rf /tmp', 'timeout 5 rm -rf /tmp',
                        'timeout -s KILL 5 rm -rf /tmp', 'sudo nice rm -rf /tmp', '\\rmdir /tmp']:
            with self.subTest(command=command):
                self.assertEqual(decide(command, says='root-level'), 'deny')

    def test_deeper_or_relative_removals_pass(self):
        for command in ['rm -rf /home/u/tmp/t/a', 'rm /a/b', 'rmdir /a/b', 'rm -f result.txt', 'rm -rf a/b',
                        'rmdir sub', 'rmdir ./sub', 'rm -f ./foo', 'echo rm /foo', 'git rm -f /foo', 'ls /tmp',
                        'rm -f /dev/null', 'rm -v /a/b >> /foo', 'rm /a/b 2>/foo',
                        "bash -c 'rm -rf /a/b'", '(rm -rf /a/b)', '\\rm /a/b', 'nice -n 5 rm /a/b', 'timeout 5 rm /a/b',
                        'rm -rf /tmp/../a/b', 'rm -rf //a/b', 'rmdir ../sub', 'rmdir a/../b', 'echo nice rm /tmp',
                        # text inside quotes is not a command, even on a later line of a multi-line string
                        'git commit -s -m "Guard: deny more shapes\n\nrm -rf /tmp is now denied"',
                        'git commit -m "Guard tweak\n\nrm \\"$x\\" is denied"',
                        'gh pr comment 1 --body "Notes:\nrmdir .. now denied"',
                        "echo 'line1\nrmdir .'", "echo 'line1\n(rm -rf /tmp)'", "echo 'line1\n\\rm -rf /'",
                        "echo 'line1\n$(rm -rf /tmp/..)'", 'echo "a\n`rmdir .`"',
                        # a quoted path with a space is one word
                        'rm -f "/My Dir/file.txt"', "rm -f '/My Dir/file.txt'", 'rmdir "/My Dir/sub"',
                        'rm -f /My\\ Dir/file.txt']:
            with self.subTest(command=command):
                self.assertEqual(decide(command), 'pass')

    def test_other_tools_and_bad_input_pass(self):
        self.assertEqual(decide("cat > f <<'EOF'\nx\nEOF", tool='Write'), 'pass')
        for raw in ['not json', '[]', '{"tool_name": "Bash", "tool_input": "cat > f <<EOF"}']:
            result = run_hook(raw)
            self.assertEqual((result.returncode, result.stdout), (0, ''), raw)



class DetachedBackgroundJobs(unittest.TestCase):
    def test_the_incident_launcher_is_denied(self):
        self.assertEqual(decide_bg(DETACHED_GATE, True, says='remove the trailing `&`'), 'deny')

    def test_each_detaching_form_is_denied_in_a_background_call(self):
        for command in ('make gate &', 'make gate > log 2>&1 &', '(make gate; echo done) &', 'nohup make gate > log 2>&1',
                        'setsid make gate', 'make gate & disown', 'make gate &\n', 'cd x && make gate &',
                        'make a & make b &'):
            self.assertEqual(decide_bg(command, True), 'deny', command)

    def test_a_background_call_that_is_the_job_passes(self):
        for command in ('make gate', 'make gate > gate.log 2>&1; echo "EXIT $?"', 'cd ~/x && make gate 2>&1 | tail -20',
                        'make a && make b', 'make gate >&2', 'make gate &> log', 'make gate 2>&1 |& tee log',
                        'python3 t.py < in.txt', 'gh pr checks 5 --watch || true'):
            self.assertEqual(decide_bg(command, True), 'pass', command)

    def test_parallel_parts_that_end_in_wait_pass(self):
        self.assertEqual(decide_bg('make a & make b & wait', True), 'pass')
        self.assertEqual(decide_bg('make a &\nmake b &\nwait $(jobs -p)', True), 'pass')

    def test_wait_must_follow_the_final_detached_launch(self):
        for command in ('make a & wait; echo done', 'make a & wait "$!" 2>&1', 'make a & wait && echo ok'):
            self.assertEqual(decide_bg(command, True), 'pass', command)
        for command in ('wait; make gate &', 'a & wait; b &', 'make gate & wait-for-it', 'make gate & (wait)'):
            self.assertEqual(decide_bg(command, True), 'deny', command)

    def test_a_foreground_call_may_detach(self):
        # The Stop hook, not this one, covers a turn that ends with nothing to wake it.
        for command in ('tmux new -d make gate &', 'chrome-agents &', DETACHED_GATE):
            self.assertEqual(decide_bg(command, False), 'pass', command)

    def test_quotes_comments_and_heredoc_bodies_are_not_commands(self):
        for command in ('echo "a & b"', "echo 'x &'", 'make gate # run it &', 'echo "nohup is not run"',
                        'python3 -I - <<\'EOF\'\nprint("a & b")\nEOF', 'cat <<-EOT\n\tnohup x &\n\tEOT\nmake gate',
                        'grep -c "&" file', 'cat <<< "a &"', 'git commit -m "Fix a & b"'):
            self.assertEqual(decide_bg(command, True), 'pass', command)

    def test_the_text_after_a_heredoc_is_still_checked(self):
        self.assertEqual(decide_bg('python3 -I - <<\'EOF\'\nprint(1)\nEOF\nmake gate &', True), 'deny')


class UnboundedWaitLoops(unittest.TestCase):
    def test_the_incident_waiter_is_denied_in_both_modes(self):
        for background in (True, False):
            self.assertEqual(decide_bg(MARKER_WAITER, background, says='agent-wait'), 'deny')

    def test_each_unbounded_loop_shape_is_denied(self):
        for command in ('until [ -f done ]; do sleep 2; done', 'while true; do sleep 5; done; echo x',
                        'while ! grep -q OK log; do sleep 5; done', 'until gh pr view 5 | grep -q MERGED; do\n  sleep 60\ndone',
                        'while sleep 5; do :; done', 'x=1; while [ $x ]; do sleep 1; done'):
            self.assertEqual(decide_bg(command, True), 'deny', command)

    def test_a_bounded_loop_passes(self):
        for command in ('end=$((SECONDS+2700)); until [ -f done ] || [ $SECONDS -ge $end ]; do sleep 5; done',
                        'timeout 30m sh -c "until [ -f done ]; do sleep 5; done"',
                        'dl=$(( $(date +%s) + 600 )); until [ -f d ]; do sleep 2; [ $(date +%s) -ge $dl ] && break; done',
                        'agent-wait --timeout 30m file gate.log "^GATE_EXIT" --pid 123'):
            self.assertEqual(decide_bg(command, True), 'pass', command)

    def test_loops_without_sleep_and_other_commands_pass(self):
        for command in ('while read -r line; do echo "$line"; done < f', 'for i in 1 2 3; do sleep 1; done',
                        'until make -q; do make; done', 'sleep 5', 'echo until; echo sleep', 'echo "until x; do sleep 1; done"'):
            self.assertEqual(decide_bg(command, True), 'pass', command)


class OtherEvents(unittest.TestCase):
    def test_other_tools_and_bad_input_pass(self):
        self.assertEqual(decide_bg(DETACHED_GATE, True, tool='Monitor'), 'pass')
        for raw in ('', 'not json', '[]', '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": {"command": 3}}'):
            out = run_hook(raw)
            self.assertEqual((out.returncode, out.stdout), (0, ''), raw)

    def test_background_is_only_true_for_the_boolean(self):
        event = {'tool_name': 'Bash', 'tool_input': {'command': 'make gate &', 'run_in_background': 'true'}}
        out = run_hook(json.dumps(event))
        self.assertEqual(out.stdout, '')

class ReviewFixes(unittest.TestCase):
    def test_a_shell_c_wrapper_does_not_hide_the_detach_or_the_loop(self):
        self.assertEqual(decide_bg("bash -c '( gmake gate > gate.log 2>&1 ) &'", True), 'deny')
        self.assertEqual(decide_bg('sh -c "until grep -q X log; do sleep 1; done"'), 'deny')

    def test_a_deadline_word_in_a_string_or_comment_does_not_bound_a_loop(self):
        self.assertEqual(decide_bg('echo "timeout noted"; until grep -q X log; do sleep 5; done'), 'deny')
        self.assertEqual(decide_bg('until grep -q X log; do sleep 5; done # deadline later'), 'deny')

    def test_bounded_shapes_that_were_denied_pass(self):
        for command in ('x=$((7 & 3)); make gate', 'make gate $(echo a & echo b)',
                        'while kill -0 $PID; do sleep 5; done',
                        'while read l; do echo "$l"; done < list; sleep 5'):
            self.assertEqual(decide_bg(command, True), 'pass', command)

    def test_break_is_not_a_deadline_and_a_deadline_must_be_in_the_loop(self):
        self.assertEqual(decide_bg('while true; do grep -q MARK log && break; sleep 5; done'), 'deny')
        self.assertEqual(decide_bg('timeout 5 true; while true; do sleep 1; done'), 'deny')
        self.assertEqual(decide_bg('end=$((SECONDS+60)); until [ -f x ] || [ $SECONDS -ge $end ]; do sleep 1; done'), 'pass')

    def test_shell_c_script_is_masked_like_a_command(self):
        self.assertEqual(decide_bg('bash -c \'curl "http://x/?a=1&b=2"\'', True), 'pass')
        self.assertEqual(decide_bg('bash -c \'echo "until we sleep"\''), 'pass')
        self.assertEqual(decide_bg("bash -c 'pkill -f gmake'"), 'deny')

    def test_quoted_comment_and_heredoc_mentions_of_sh_c_pass(self):
        for command in ('echo "sh -c \'pkill -f gate\'"', 'echo "sh -c \'while true; do sleep 1; done\'"',
                        "echo ok\n# example: bash -c 'pkill -f gate' is bad",
                        'cat <<EOF\nnote: use bash -c "pkill -f gate" carefully\nEOF'):
            self.assertEqual(decide_bg(command), 'pass', command)
        self.assertEqual(decide_bg('bash -c "echo \\"a & b\\""', True), 'pass')

    def test_a_deadline_elsewhere_does_not_excuse_a_shell_script_loop(self):
        for command in ("echo deadline; sh -c 'while true; do sleep 1; done'",
                        "timeout 5 true; sh -c 'while true; do sleep 1; done'"):
            self.assertEqual(decide_bg(command), 'deny', command)
        self.assertEqual(decide_bg("timeout 30m sh -c 'while true; do sleep 1; done'"), 'pass')

    def test_pkill_with_a_prefix_path_or_long_flag_is_denied(self):
        for command in ('sudo pkill -f gate', 'env X=1 pkill -f gate', '/usr/bin/pkill -f gate', 'pkill --full gate',
                        'sudo -u root pkill -f gate', 'nice -n 10 pkill -f gate'):
            self.assertEqual(decide_bg(command), 'deny', command)

    def test_a_sleep_after_an_inner_loop_still_belongs_to_the_outer_loop(self):
        for command in ('while true; do for f in a b; do echo $f; done; sleep 5; done',
                        'until false; do\n  while read x; do echo $x; done < f\n  sleep 5\ndone'):
            self.assertEqual(decide_bg(command), 'deny', command)
        for command in ('end=$((SECONDS+9)); while [ $SECONDS -lt $end ]; do for f in a; do :; done; sleep 5; done',
                        'for f in a b; do while read x; do :; done; done; sleep 5'):
            self.assertEqual(decide_bg(command), 'pass', command)

    def test_a_long_wrapper_option_with_a_value_does_not_hide_the_command(self):
        for command in ('sudo --user root pkill -f gate', 'timeout --kill-after 5 10 pkill -f gate',
                        'env --unset X pkill -f gate', 'nice --adjustment 5 pkill -f gate', 'sudo --user=root pkill -f gate'):
            self.assertEqual(decide_bg(command), 'deny', command)
        self.assertEqual(decide_bg('sudo --user root pkill gate'), 'pass')
        for command in ('sudo --user root rm -rf /tmp', 'timeout --kill-after 5 10 rm -rf /tmp'):
            self.assertEqual(decide_bg(command), 'deny', command)

    def test_a_leading_expansion_is_no_command_word(self):
        for command in ('${SUDO:-} pkill -f gate', '$(echo) pkill -f gate', '`echo` pkill -f gate', '$PRE pkill -f gate'):
            self.assertEqual(decide_bg(command), 'deny', command)
        self.assertEqual(decide_bg('$(echo) ls'), 'pass')
        self.assertEqual(decide_bg('${SUDO:-} pkill gate'), 'pass')

    def test_an_inner_loop_ended_by_an_ampersand_leaves_the_outer_loop_matched(self):
        for command in ('while true; do for f in a; do sleep 1 & done; sleep 5; done; timeout 1 true',
                        'while true; do for f in a; do sleep 1 & done; sleep 5; done; echo deadline',
                        'while true; do time for f in a; do :; done; sleep 5; done; echo deadline',
                        'while true; do ! for f in a; do :; done; sleep 5; done; echo deadline',
                        'if x; then while true; do select f in a; do :; done; sleep 5; done; fi; echo deadline',
                        'if x; then :; else while true; do for f in a; do :; done; sleep 5; done; fi; echo deadline'):
            self.assertEqual(decide_bg(command), 'deny', command)

    def test_a_variable_as_the_program_is_not_skipped_before_a_command_that_is_not_a_wrapper(self):
        for command in ('$GIT rm $x', '${GIT:-git} rm "$f"', '"$PODMAN" rm -f "$c"', 'G=git; $G rm -r --cached "$p"'):
            self.assertEqual(decide_bg(command), 'pass', command)
        for command in ('$A$B pkill -f gate', '${A}$B pkill -f gate', '$1 pkill -f gate', '$@ pkill -f gate',
                        '$* pkill -f gate', '$A $B pkill -f gate'):
            self.assertEqual(decide_bg(command), 'deny', command)
        self.assertEqual(decide_bg('${SUDO:-sudo} pkill -f gate'), 'deny')  # sudo, or whatever SUDO holds
        self.assertEqual(decide_bg('${X:+y} pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('${X%-*} pkill -f gate'), 'deny')

    def test_only_a_real_timeout_excuses_a_shell_script_loop(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide_bg('deadline=30 ' + loop), 'deny')
        self.assertEqual(decide_bg('timeout 30s ' + loop), 'pass')
        self.assertEqual(decide_bg('/usr/bin/timeout 30s ' + loop), 'pass')
        self.assertEqual(decide_bg('timeout 30s 2>&1 ' + loop), 'pass')

    def test_pkill_check_is_linear_and_wrapper_aware(self):
        start = time.time()
        self.assertEqual(decide_bg('command ' * 200 + 'true'), 'pass')
        self.assertEqual(decide_bg('sudo ' * 100 + 'pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('FOO=1 BAR=2 pkill -9 -f gate'), 'deny')
        self.assertEqual(decide_bg('pkill gate'), 'pass')
        self.assertEqual(decide_bg('echo pkill -f gate'), 'pass')
        self.assertLess(time.time() - start, 3)

    def test_pkill_redirection_closed_descriptors_and_huge_input(self):
        self.assertEqual(decide_bg('pkill -f>/dev/null gate'), 'deny')
        self.assertEqual(decide_bg("timeout 1s 2>&- sh -c 'while true; do sleep 1; done'"), 'pass')
        start = time.time()
        self.assertEqual(decide_bg('pkill -f x ' * 4_000), 'pass')  # over the size cap: not judged
        self.assertEqual(decide_bg('pkill -f x ' * 1_000), 'deny')  # under it: judged
        self.assertEqual(decide_bg('pkill ' * 2_000), 'pass')  # no -f
        self.assertEqual(decide_bg('1' * 30_000 + " sh -c 'true'"), 'pass')
        self.assertLess(time.time() - start, 3)

    def test_an_escaped_newline_in_a_double_quoted_script_is_joined(self):
        self.assertEqual(decide_bg('bash -c "while true; do \\\nsleep 1; done"'), 'deny')

    def test_wrapper_options_are_read_per_wrapper_and_redirections_skipped(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide_bg('env -i pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('sudo -n pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('exec -a timeout ' + loop), 'deny')
        self.assertEqual(decide_bg('pkill gate >-f'), 'pass')
        self.assertEqual(decide_bg('</dev/null timeout 1s ' + loop), 'pass')
        self.assertEqual(decide_bg('2>/dev/null pkill -f gate'), 'deny')

    def test_ampersand_redirections_are_not_separators(self):
        self.assertEqual(decide_bg("printf '%s\\n' &>log pkill -f gate"), 'pass')
        self.assertEqual(decide_bg('pkill &>/dev/null -f gate'), 'deny')
        self.assertEqual(decide_bg('pkill -f gate 2>&1'), 'deny')
        self.assertEqual(decide_bg('env -S pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('true && pkill -f gate'), 'deny')

    def test_the_executable_decides_not_a_word_in_the_segment(self):
        loop = "sh -c 'while true; do sleep 1; done'"
        self.assertEqual(decide_bg('env -u timeout ' + loop), 'deny')
        self.assertEqual(decide_bg('nice -n 5 timeout 30s ' + loop), 'pass')
        self.assertEqual(decide_bg("stdbuf -oL printf '%s\\n' pkill -f"), 'pass')
        self.assertEqual(decide_bg('true; sudo -u root pkill -f gate'), 'deny')
        self.assertEqual(decide_bg('pkill gate; pkill -f gate'), 'deny')

    def test_a_dollar_escape_in_a_double_quoted_script_is_undone(self):
        self.assertEqual(decide_bg('bash -c "while (( \\$SECONDS < 2 )); do sleep 1; done"'), 'pass')

    def test_nested_parentheses_in_arithmetic_do_not_look_like_a_detach(self):
        self.assertEqual(decide_bg('x=$(( (7) & 3 )); make gate', True), 'pass')

    def test_a_loop_with_a_file_named_done_is_still_a_loop(self):
        self.assertEqual(decide_bg('until [ -f done ]; do sleep 2; done'), 'deny')

    def test_pkill_f_is_denied_and_plain_kill_passes(self):
        self.assertEqual(decide_bg("pkill -f 'gmake gate'", says='TaskStop'), 'deny')
        self.assertEqual(decide_bg('pkill -9 -f gmake'), 'deny')
        self.assertEqual(decide_bg('kill 1234'), 'pass')
        self.assertEqual(decide_bg('echo "pkill -f x"'), 'pass')


RM_RUNTIME = 'literal absolute path'
ROOT_LEVEL = 'root-level path'
RMDIR_CWD = 'rmdir the working directory'


class OneScriptReadsEveryCommandOnce(unittest.TestCase):
    """Wrappers, shell -c strings and the quote state are read in one place, so each check sees them alike."""

    def check(self, cases, background=False):
        for command, says in cases:
            with self.subTest(command=command):
                self.assertEqual(decide_bg(command, background, says=says), 'deny')

    def test_osascript_and_sfltool_on_a_later_line_are_denied_like_those_on_the_first(self):
        self.check([("echo hi\nosascript -e 'tell application \"Finder\" to quit'", 'osascript'),
                    ("cd x\n\nmake & osascript -e 'tell app \"Finder\" to activate'", 'osascript'),
                    ('ls\nsfltool dumpbtm', 'sfltool')])

    def test_a_hash_after_a_backslash_newline_is_no_comment(self):
        # bash joins the lines: `echo a#x; rm -rf $D` runs the rm
        self.check([('echo a\\\n#x; rm -rf $D', 'literal absolute')])
        self.passes(['echo a \\\n#x; rm -rf $D'])  # after a space it starts a comment

    def test_command_v_runs_nothing(self):
        self.passes(['command -v sfltool', 'if command -v sfltool >/dev/null; then echo yes; fi', 'command -v cat > f <<E',
                     'command -V osascript', 'command -pv rm', 'command -vp rm'])

    def test_a_clobber_redirect_a_quoted_command_and_a_backtick_target_do_not_hide_the_command(self):
        # Found in review of the merge: the old guards denied the first and last of these; the quoted words were never denied.
        self.check([('>| out rm -rf /tmp', ROOT_LEVEL), ('>| out sfltool dumpbtm', 'sfltool'),
                    ('>| out cat <<EOF\nhi\nEOF', 'Write tool'), ('"rm" -rf /tmp', ROOT_LEVEL), ("'rm' -rf /tmp", ROOT_LEVEL),
                    ('"sfltool" dumpbtm', 'sfltool'), ("'cat' <<EOF > f\nhi\nEOF", 'Write tool'),
                    ('rm -rf `echo $HOME`', RM_RUNTIME), ('rm -rf `pwd`/x', RM_RUNTIME)])
        self.passes(['echo `rm -f /a/b/c`', 'echo "rm -rf /tmp"', "'rm -rf /tmp'", 'echo hi >| /a/b/c'])

    def test_env_with_a_bare_dash_runs_the_command_after_it(self):
        self.check([('env - rm -rf /tmp', ROOT_LEVEL), ('env - sfltool dumpbtm', 'sfltool'),
                    ('env - cat > f <<EOF\nx\nEOF', 'Write tool')])
        self.check([('env - pkill -f gate', 'TaskStop')], background=True)

    def test_tee_with_a_stdout_redirect_writes_a_file(self):
        self.check([('tee > f <<EOF\nx\nEOF', 'Write tool'), ('cat <<EOF | tee > f\nx\nEOF', 'Write tool'),
                    ('tee >> f <<EOF\nx\nEOF', 'Edit tool'), ('tee -a f > g <<EOF\nx\nEOF', 'Write tool')])
        self.passes(['tee > /dev/null <<EOF\nx\nEOF', 'tee >&2 <<EOF\nx\nEOF'])

    def test_osascript_fed_by_a_heredoc_in_another_stage_is_judged_like_one_fed_directly(self):
        script = 'tell application "Finder" to quit'
        self.check([(f"cat <<'EOF' | osascript\n{script}\nEOF", 'osascript'),
                    (f"osascript < <(cat <<'EOF'\n{script}\nEOF\n)", 'osascript')])
        self.passes(["cat <<'EOF' | osascript\ndisplay notification \"hi\"\nEOF"])
        # a heredoc that feeds another command, or an earlier line, is no script of this osascript (review of the merge)
        self.passes([f"cat <<'EOF'\n{script}\nEOF\nosascript -e 'display notification \"hi\"'",
                     f"cat <<'EOF' | wc -l ; osascript -e 'display notification \"hi\"'\n{script}\nEOF"])

    def test_arguments_after_a_substitution_stay_with_their_command(self):
        self.check([('rm -rf `true` /tmp', RM_RUNTIME), ('rm -rf <(true) /tmp', ROOT_LEVEL), ('rmdir $(pwd)/x ..', 'working directory'),
                    ('rmdir `true` .', 'working directory'), ("osascript $(echo a) -e 'tell application \"Finder\" to quit'", 'osascript'),
                    ('X=`date`/a rm -rf /tmp', ROOT_LEVEL), ('rm -rf $(true) $D', RM_RUNTIME)])
        self.check([('pkill `true` -f gate', 'TaskStop'), ('pkill -P $(cat pid) -f gate', 'TaskStop')], background=True)
        self.passes(['echo `date` /tmp', 'ls $(pwd) /tmp'])

    def test_a_shell_after_another_shell_name_is_still_read(self):
        self.check([("docker run -e SHELL=/bin/sh img sh -c 'rm -rf /tmp'", ROOT_LEVEL),
                    ("find . -name sh -exec sh -c 'rm -rf /tmp' _ {} \\;", ROOT_LEVEL)])
        self.check([("podman run --entrypoint /bin/sh img sh -c 'pkill -f gate'", 'TaskStop')], background=True)

    def passes(self, commands, background=False):
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(decide_bg(command, background), 'pass')

    def test_a_wrapper_with_options_does_not_hide_a_removal_or_an_os_prompt(self):
        self.check([('env -i rm -rf "$D"', RM_RUNTIME), ('env -i rm -rf /tmp', ROOT_LEVEL),
                    ('command -p rm -rf "$D"', RM_RUNTIME), ('exec -a x rm -rf /tmp', ROOT_LEVEL),
                    ('env -i sfltool dumpbtm', 'sfltool'), ('env -u X -C /x rm -rf /home', ROOT_LEVEL),
                    ('nice -n 5 env -i rm -rf /tmp', ROOT_LEVEL), ('sudo -u root -- rm -rf $D', RM_RUNTIME),
                    ('timeout 10 sfltool dumpbtm', 'sfltool'), ('timeout -k 5 10 sfltool dumpbtm', 'sfltool'),
                    ('nohup env FOO=1 rmdir ..', RMDIR_CWD), ('env -i osascript -e \'tell application "Finder" to quit\'',
                                                              'osascript')])

    def test_a_leading_redirect_does_not_hide_a_removal(self):
        self.check([('2>/dev/null rm -rf $D', RM_RUNTIME), ('> log rm $x', RM_RUNTIME), ('f() { rmdir .; }', RMDIR_CWD),
                    ('f() { rm -rf /tmp; }', ROOT_LEVEL)])

    def test_wrapped_commands_that_are_fine_pass(self):
        self.passes(['env -i make gate', 'env FOO=1 make gate', 'command -v rg', 'exec true', 'nice -n 5 make gate',
                     'timeout -k 5 10 make gate', 'env -i rm -rf /home/u/tmp/t/a', 'command -p rm /home/u/tmp/t/x',
                     'heavy-wait && make gate', 'heavy-wait && ~/laptop-setup/.venv/bin/python3 -I scripts/test-x.py'])

    def test_a_shell_string_is_read_whatever_the_options_before_its_c(self):
        self.check([("sh -c 'rm -rf /tmp'", ROOT_LEVEL), ("bash -c 'rmdir .'", RMDIR_CWD),
                    ("bash -c 'sfltool dumpbtm'", 'sfltool'), ("bash -lc 'rm -rf /tmp'", ROOT_LEVEL),
                    ("bash -ec 'rmdir ..'", RMDIR_CWD), ("sh -ec 'sfltool dumpbtm'", 'sfltool'),
                    ("bash -o pipefail -e -c 'rm -rf /home'", ROOT_LEVEL), ("bash -o errexit -c 'rm -rf $D'", RM_RUNTIME),
                    ("sudo -n bash -c 'rm -rf /srv'", ROOT_LEVEL), ("env FOO=1 bash -c 'rm -rf /opt'", ROOT_LEVEL),
                    ("timeout 5 bash -c 'rmdir .'", RMDIR_CWD), ("ssh host bash -lc 'rm -rf /tmp'", ROOT_LEVEL),
                    ("podman run --rm img sh -c 'rm -rf /var'", ROOT_LEVEL), ('bash -c "rm -rf /tmp"', ROOT_LEVEL)])
        self.check([("bash -o pipefail -c 'pkill -f gate'", 'TaskStop'), ("bash -lc 'pkill -f gate'", 'TaskStop'),
                    ("bash -o errexit -c 'while true; do sleep 1; done'", 'agent-wait'),
                    ("bash -lc 'until false; do sleep 1; done'", 'agent-wait')])
        self.check([("bash -o pipefail -c 'make gate &'", 'remove the trailing')], background=True)

    def test_a_shell_string_inside_a_shell_string_is_read(self):
        self.check([("bash -c \"bash -c 'rm -rf /tmp'\"", ROOT_LEVEL),
                    ("bash -c \"bash -o pipefail -c 'pkill -f gate'\"", 'TaskStop'),
                    ("sh -c \"sh -c 'sh -c \\\"rm -rf /tmp\\\"'\"", ROOT_LEVEL)])
        deep = "rm -rf /tmp"
        for _ in range(10):
            deep = "bash -c '%s'" % deep.replace("'", "'\\''")
        self.check([(deep, 'nest')])

    def test_a_shell_string_that_is_fine_passes(self):
        self.passes(['bash -c "echo hi"', "bash -lc 'make gate'", "bash -o pipefail -c 'make gate | tail'",
                     "bash -c 'rm -rf /a/b'", "bash -c \"bash -c 'rm -f /a/b/c'\"", "bash -o pipefail -c 'ls /tmp'",
                     "timeout 30m bash -c 'while true; do sleep 1; done'", "timeout -k 5 30m bash -lc 'until false; do sleep 1; done'"])

    def test_the_heredoc_is_found_after_an_ampersand_if_and_wrappers(self):
        for command in ('make & cat > f <<E\nx\nE', 'if cat > f <<E\nx\nE\nthen :; fi', 'nohup cat > f <<E\nx\nE',
                        'time cat > f <<E\nx\nE', 'nice -n 5 cat > f <<E\nx\nE', 'exec cat > f <<E\nx\nE',
                        'env VAR=x cat > f <<E\nx\nE', 'command cat > f <<E\nx\nE', 'timeout 5 cat > f <<E\nx\nE',
                        'make & tee f <<E\nx\nE', 'nohup tee f <<E\nx\nE', 'while true; do cat > f <<E\nx\nE\ndone',
                        'x=$(cat > f <<E\nx\nE\n)', 'cat >> $(agent-handoff path) <<EOF\nx\nEOF'):
            with self.subTest(command=command):
                self.assertEqual(decide(command), 'deny')
        for command in ('make & git commit -F - <<E\nx\nE', 'if python3 - <<E\nx\nE\nthen :; fi',
                        'nohup sudo tee /etc/f <<E\nx\nE', 'cat <<E | wc -l\nx\nE'):
            with self.subTest(command=command):
                self.assertEqual(decide(command), 'pass')

    def test_the_append_hint_names_the_edit_tool_and_the_write_hint_does_not(self):
        for command in ("cat >> log.txt <<'EOF'\nx\nEOF", "tee -a f <<'EOF'\nx\nEOF", "tee --append f <<'EOF'\nx\nEOF",
                        "cat <<'EOF' | tee -a f\nx\nEOF", 'cat <<EOF >> f\nx\nEOF'):
            with self.subTest(command=command):
                self.assertEqual(decide(command, says='Write tool'), 'deny')
                self.assertEqual(decide(command, says='not a Bash heredoc'), 'deny')
                self.assertEqual(decide(command, says='Edit tool'), 'deny')
        for command in ("cat > f <<'EOF'\nx\nEOF", "tee f <<'EOF'\nx\nEOF", "cat > a >> b <<'EOF'\nx\nEOF"):
            with self.subTest(command=command):
                result = subprocess.run([sys.executable, '-I', str(HOOK)], input=json.dumps(
                    {'tool_name': 'Bash', 'tool_input': {'command': command}}), capture_output=True, text=True)
                reason = json.loads(result.stdout)['hookSpecificOutput']['permissionDecisionReason']
                self.assertIn('Write tool', reason)
                self.assertNotIn('Edit tool', reason)

    def test_an_escaped_quote_in_an_ansi_c_string_does_not_hide_the_rest(self):
        self.check([("echo $'it\\'s' ; rm -rf \"$D\"", RM_RUNTIME), ("echo $'it\\'s' ; rm -rf /tmp", ROOT_LEVEL),
                    ("echo $'it\\'s' ; cat > f <<EOF\nx\nEOF", 'Write tool'), ("echo $'a\\'b'; pkill -f gate", 'TaskStop'),
                    ("echo $'it\\'s' ; cat > f <<'EOF'\nx\nEOF", 'Write tool'),
                    ("echo $'a\\\\' ; rm -rf $D", RM_RUNTIME)])
        self.passes(["echo $'it\\'s' ; ls", "echo $'a b' ; rm -f /a/b/c", "printf '%s' $'x'", "echo $$'x' ; ls",
                     "echo $'it\\'s; rm -rf /tmp'", "echo \"$'\" ; ls"])
        self.check([("echo $$'x' ; rm -rf $D", RM_RUNTIME), ("echo $$'a\\' ; rm -rf /tmp", ROOT_LEVEL)])  # $$ is a pid, 'a\' a string

    def test_the_heredoc_delimiter_is_read_the_same_for_the_waiting_checks(self):
        self.check([('cat <<EOF-1\nhi\nEOF-1\nuntil false; do sleep 1; done', 'agent-wait'),
                    ('cat <<E"OF"\nhi\nEOF\nuntil false; do sleep 1; done', 'agent-wait'),
                    ("cat <<-'EOF'\n\thi\n\tEOF\nuntil false; do sleep 1; done", 'agent-wait'),
                    ('cat <<EOF-1\nhi\nEOF-1\npkill -f gate', 'TaskStop')])
        self.check([('cat <<EOF-1\nhi\nEOF-1\nmake gate &', 'remove the trailing')], background=True)
        self.passes(['cat <<EOF-1\nuntil false; do sleep 1; done\nEOF-1\nls', 'cat <<E"OF"\npkill -f gate\nEOF\nls'])

    def test_text_that_only_looks_like_a_heredoc_swallows_no_later_line(self):
        # Found in review: a "$(" or << inside '...', a comment or after a backslash was read as a heredoc, and its
        # phantom body hid the lines after it.
        for first in ['echo "" \'$( <<EOF\'', 'echo "" # $( <<EOF', 'echo "$(echo \'<<EOF\')"', 'echo "\\$( <<EOF"']:
            self.check([(first + '\nrm -rf /tmp', ROOT_LEVEL), (first + '\npkill -f gate', 'TaskStop')], background=True)
        self.passes(['cat <<EOF\nrm -rf /tmp\nEOF\nls', 'echo "$(cat <<EOF\nrm -rf /tmp\nEOF\n)"\nls'])

    def test_a_shift_or_an_unclosed_heredoc_swallows_no_later_line(self):
        for first in ['echo $(( 1\n << 2 ))', 'a[1<<2]=0', 'echo ${x:1<<2}', "cat <<$'E\\x41'\nx\nEA"]:
            self.check([(first + '\nrm -rf /tmp', ROOT_LEVEL)])

    def test_long_commands_are_read_in_linear_time(self):
        for command in ['cat ' + '<<E ' * 5000 + '| tee /dev/null', 'echo "' + '\\"<<a ' * 3000 + '"', 'while a; ' * 4000 + 'echo hi']:
            start = time.monotonic()
            decide(command)
            self.assertLess(time.monotonic() - start, 2)  # was 8 s, 9 s and 4 s

    def test_a_command_inside_any_substitution_is_read_as_a_command(self):
        # Found in audit: the shell scripts of `$(...)`, backticks and `<(...)` were never read.
        for form in ["x=$(%s)", "echo $(%s)", "`%s`", "cat <(%s)", "tee >(%s)"]:
            self.check([(form % "sh -c 'rm -rf $D'", RM_RUNTIME), (form % "bash -lc 'rm -rf /tmp'", ROOT_LEVEL),
                        (form % 'rmdir $(true) ..', 'working directory'), (form % 'rm -rf /tmp', ROOT_LEVEL),
                        (form % "sfltool dumpbtm", 'sfltool')])
            self.check([(form % "sh -c 'pkill -f gate'", 'TaskStop'), (form % 'pkill $(true) -f gate', 'TaskStop'),
                        (form % "sh -c 'while true; do sleep 1; done'", 'agent-wait')], background=True)
        self.check([("x=$(bash -c 'make gate &')", 'remove the trailing')], background=True)
        self.passes(['echo $(ls /a/b)', 'echo `rm -f /a/b/c`', 'cat <(echo $(date))', "x=$(sh -c 'ls')"])

    def test_a_process_substitution_with_parentheses_inside_keeps_the_words_after_it(self):
        self.check([('cat <(echo $(true)) > f <<EOF\nhi\nEOF', 'Write tool'), ('cat <((true)) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('tee <(echo $(true)) f <<EOF\nx\nEOF', 'Write tool'), ('rm -rf <(echo $(true)) /tmp', ROOT_LEVEL),
                    ('rmdir <(echo $(true)) .', 'working directory'),
                    ("osascript < <(echo $(true); echo 'tell application \"Finder\" to quit')", 'osascript')])
        self.check([('pkill <(echo $(true)) -f gate', 'TaskStop')], background=True)

    def test_repeated_shell_names_before_a_script_judge_it_once(self):
        inner = 'echo hi'
        for _ in range(5):  # was exponential: 695 bytes took more than 5 s
            inner = 'sh -o ' * 10 + "sh -c '%s'" % inner.replace("'", "'\\''")
        for command in [inner, 'sh -o ' * 2000 + "sh -c '" + 'echo hi; ' * 500 + "'"]:
            start = time.monotonic()
            self.assertEqual(decide(command), 'pass')
            self.assertLess(time.monotonic() - start, 2)
        self.check([('sh -o sh -o sh -c "rm -rf /tmp"', ROOT_LEVEL)])

    def test_a_phantom_heredoc_stays_open_for_no_later_line_even_if_its_word_comes_back(self):
        # Found in audit: the lines after text that only looks like a heredoc were skipped up to a later line equal to its word.
        for first in ['echo "$(echo "x"; echo $((1<<2 )))"', 'a[1<<2 ]=0', 'echo ${x:1<<2 }', 'echo $(( 1\n << 2 ))']:
            for last in ['echo "\n2\n"', '2']:
                self.check([(f'{first}\nrm -rf /tmp\n{last}', ROOT_LEVEL)])
        self.check([('echo \'hello\n"$(cat <<EOF\n\' ; pkill -f gate ; echo "\nEOF\n"', 'TaskStop')], background=True)
        self.passes(['echo "$(cat <<EOF\nrm -rf /tmp\nEOF\n)"\nls', 'echo "$(echo "x"; cat <<EOF\nrm -rf /tmp\nEOF\n)"\nls'])

    def test_a_command_inside_a_substitution_keeps_its_substitution_arguments_for_a_file_heredoc(self):
        self.check([('$(cat $(true) > f <<EOF\nx\nEOF\n)', 'Write tool'), ('x=`cat $(true) >> f <<EOF\nx\nEOF\n`', 'Edit tool'),
                    ('echo $(echo $(cat $(true) > f <<EOF\nx\nEOF\n))', 'Write tool')])

    def test_a_substitution_is_judged_with_the_heredoc_bodies_of_the_command_around_it(self):
        # Found in cloud review: the text of a substitution has no heredoc bodies, so a captured osascript or a shell fed by a
        # heredoc passed where the old guards denied it.
        self.check([('X=$(osascript <<\'EOF\'\ntell application "Finder" to quit\nEOF\n)', 'osascript'),
                    ('x=$(bash -c "$S" <<EOF\nrm -rf $x\nEOF\n)', RM_RUNTIME)])
        self.passes(['X=$(osascript <<\'EOF\'\ndisplay notification "x"\nEOF\n)'])

    def test_the_words_after_a_glob_group_stay_with_their_command(self):
        # Found in cloud review: the parentheses of !(keep) and *(N) split the command, so the rest was read as a subshell.
        self.check([('rm -rf !(keep) /tmp', ROOT_LEVEL), ('rm -rf !($KEEP)', RM_RUNTIME), ('rm -rf dist/*(N) $D', RM_RUNTIME),
                    ('rm -rf @(a|b) /tmp', ROOT_LEVEL)])
        self.passes(['rm -rf /a/b/!(keep)', 'ls !(a|b)', 'files=(a b c)', '(cd /a/b; ls)', 'echo $(( (1+2) * 3 ))'])

    def test_a_zsh_brace_without_spaces_runs_its_command(self):
        self.check([('{rm -rf /tmp}', ROOT_LEVEL), ('{sfltool dumpbtm}', 'sfltool'), ('{sh -c "rm -rf /tmp"}', ROOT_LEVEL)])
        self.passes(['echo {a,b}', 'ls {}', 'find . -exec ls {} +'])

    def test_a_file_heredoc_inside_a_process_substitution_is_seen(self):
        self.check([('cat <(cat > f <<EOF\nhi\nEOF\n)', 'Write tool'), ('cat <(tee f <<EOF\nhi\nEOF\n)', 'Write tool')])
        self.passes(['cat <(cat <<EOF\nhi\nEOF\n)', 'cat > /dev/null <<EOF\nhi\nEOF'])

    def test_the_paren_of_a_case_pattern_does_not_end_a_substitution(self):
        self.check([('echo $(case a in a) pkill -f gate;; esac)', 'TaskStop'), ('echo $(case a in a|b) rm -rf /tmp;; esac)', ROOT_LEVEL)],
                   background=True)
        self.check([('echo $(case a in a) rm -rf /tmp;; esac)', ROOT_LEVEL)])
        self.passes(['echo $(case a in a) echo x;; esac) y', 'echo $(echo case x); ls', 'echo "$(case $x in a) echo y;; esac)"'])

    def test_osascript_in_a_group_fed_by_a_heredoc_is_judged_by_the_heredoc(self):
        self.check([('{ osascript; } <<EOF\ntell application "Finder" to quit\nEOF', 'osascript'),
                    ('( osascript ) <<EOF\ntell application "Finder" to quit\nEOF', 'osascript')])
        self.passes(['{ osascript; } <<EOF\ndisplay notification "x"\nEOF'])


    def test_a_negated_subshell_or_a_brace_group_is_no_glob(self):
        # Found in round 5: the glob blanking hid the body of !(pkill -f gate) and {(rm -rf /tmp)}. A glob group has no space in it
        # and is no command, so after a separator or a keyword the parentheses stay a subshell.
        self.check([('!(pkill -f gate)', 'TaskStop'), ('cd /x && !(pkill -f gate)', 'TaskStop'), ('!(true | pkill -f gate)', 'TaskStop'),
                    ('if !(sfltool dumpbtm); then :; fi', 'sfltool'), ('{(rm -rf /tmp)}', ROOT_LEVEL),
                    ('rm -rf !(keep) /tmp', ROOT_LEVEL), ('rm -rf *(N) /tmp', ROOT_LEVEL)], background=True)
        self.passes(['ls !(a|b)', 'echo !(a) x', 'rm -rf /a/b/!(keep)'], background=True)

    def test_a_file_heredoc_after_a_glob_group_is_seen(self):
        self.check([('cat !(keep) > f <<EOF\nhi\nEOF', 'Write tool'), ('cat *(N) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('cat <(cat !(keep) > f <<EOF\nhi\nEOF\n)', 'Write tool')])
        self.passes(['cat !(keep) <<EOF\nhi\nEOF', 'cat !(keep) > /dev/null <<EOF\nhi\nEOF'])

    def test_a_zsh_brace_reads_the_wrappers_and_the_flags_inside_it(self):
        # Found in round 5: only a bare {rm ...} was read; {sudo rm ...}, {FOO=1 rm ...}, {! rm ...} and -f} were not.
        self.check([('{sudo rm -rf /tmp}', ROOT_LEVEL), ('{env rm -rf /tmp}', ROOT_LEVEL), ('{timeout 5 rm -rf /tmp}', ROOT_LEVEL),
                    ('{FOO=1 rm -rf /tmp}', ROOT_LEVEL), ('{! rm -rf /tmp}', ROOT_LEVEL), ('{sudo sfltool dumpbtm}', 'sfltool'),
                    ('{pkill gate -f}', 'TaskStop'), ('{ pkill gate -f}', 'TaskStop'), ('{env cat > f <<EOF\nhi\nEOF\n}', 'Write tool')],
                   background=True)
        self.passes(['{sudo ls /tmp}', 'echo {a,b}', 'pkill gate'], background=True)

    def test_osascript_is_fed_by_the_heredoc_of_its_own_group_only(self):
        # Found in round 5: a group's heredoc piped on into osascript was missed, one on another line was read as its own, and the
        # search of the whole command for each osascript was quadratic.
        script = '\ntell application "Finder" to quit\nEOF\n'
        self.check([("{ cat <<'EOF'; } | osascript" + script, 'osascript'), ("( cat <<'EOF'; ) | osascript" + script, 'osascript'),
                    ("{ cat <<'EOF' && true; } | osascript" + script, 'osascript')])
        self.passes(["{ cat; } <<'EOF'" + script + "osascript -e 'display notification \"hi\"'",
                     "{ cat <<'EOF'; }" + script + "osascript -e 'display notification \"hi\"'"])
        start = time.monotonic()
        self.assertEqual(decide('osascript -e 1\n' * 10000), 'pass')
        self.assertLess(time.monotonic() - start, 3)

    def test_a_substitution_inside_a_process_substitution_does_not_hide_its_file_heredoc(self):
        # Found in round 5: the `$(true)` and the `<(true)` inside `<(cat ... > f <<EOF)` kept the cat from being read.
        self.check([('cat <(cat $(true) > f <<EOF\nhi\nEOF\n)', 'Write tool'), ('cat <(cat <(true) > f <<EOF\nhi\nEOF\n)', 'Write tool')])
        start = time.monotonic()  # the positions of the heredocs are searched by bisection, not once per substitution
        self.assertEqual(decide('cat ' + '$(a) <<E ' * 10000), 'pass')
        self.assertLess(time.monotonic() - start, 3)

    def test_wait_is_a_command_not_a_printed_word_and_a_detach_in_a_process_substitution_counts(self):
        self.check([('make a & echo if wait', 'wait'), ('make a & echo do wait', 'wait'), ('make a & echo then wait', 'wait'),
                    ('cat <(make a &)', 'background'), ('echo <(nohup make a)', 'background')], background=True)
        self.passes(['make a & wait', 'make a & if true; then wait; fi', 'for i in 1; do make a & done; wait',
                     'make a & echo hi; ! wait', 'diff <(sort a 2>&1) <(sort b)'], background=True)

    def test_case_and_esac_are_keywords_only_in_command_position(self):
        # Found in round 5: `sudo case` and `undo case` opened a case that never closed, hiding what came after the substitution,
        # and an `esac` argument closed a real case early; slicing the text before each `case` was quadratic.
        self.check([('echo $(grep -l sudo case); make gate &', 'background'), ('echo $(echo undo case); nohup make gate', 'background')],
                   background=True)
        self.check([('rmdir $(echo undo case) .', 'working directory'), ('rmdir $(echo esac) .', 'working directory'),
                    ('cat $(echo undo case) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('echo $(case a in a) echo esac;; b) echo x;; esac) ; rm -rf /tmp', ROOT_LEVEL)])
        self.passes(['echo $(case a in a) echo x;; esac) ok', 'if x; then case a in a) echo x;; esac; fi'])
        start = time.monotonic()
        self.assertEqual(decide('echo $(' + ';case ' * 100000 + ')'), 'pass')
        self.assertLess(time.monotonic() - start, 5)

    def test_esac_after_a_brace_a_fi_a_done_or_in_closes_the_case(self):
        # Found in round 6: command_position() refused these, so the substitution swallowed the rest of the line.
        self.check([('echo $(case a in a) { echo hi; } esac); make gate &', 'background'),
                    ('echo $(case a in a) if true; then echo hi; fi esac); make gate &', 'background'),
                    ('echo $(case a in a) for i in 1; do echo hi; done esac); make gate &', 'background'),
                    ('echo $(case a in esac); make gate &', 'background')], background=True)
        self.check([('rmdir $(case a in esac) .', 'working directory'), ('cat $(case a in esac) > f <<EOF\nhi\nEOF', 'Write tool')])
        self.check([('rmdir $(echo esac) .', 'working directory')])

    def test_a_long_command_of_substitutions_is_judged_in_linear_time(self):
        # Found in round 6: the whole command was searched again for each substitution.
        for command in ('\n' + '$(osascript <<E)' * 4000, '\n' + '$(sh -c a)' * 5000, '\n' + '$(sh -c a)' * 1500 + ' ; ' + ('(;rm ' + 'a' * 290 + ')') * 80):
            start = time.monotonic()
            decide(command)
            self.assertLess(time.monotonic() - start, 3, command[:30])

    def test_a_heredoc_reaches_the_osascript_downstream_of_a_group_and_inside_every_compound_command(self):
        # Found in round 6: only the first command after `{ cat <<EOF; } |` was marked, a redirect before the pipe or the heredoc
        # hid the group, a `fi` or `done` ended no group, and the `)` of a case pattern closed the brace group.
        script = '\ntell application "Finder" to quit\nEOF'
        for head in ("{ cat <<'EOF'; } | tr a b | osascript", "{ cat <<'EOF'; } 2>/dev/null | osascript",
                     "{ osascript; } 2>/dev/null <<'EOF'", "{ cat <<'EOF'; } | { osascript; }", "cat <<'EOF' | { echo a; osascript; }",
                     "if true; then osascript; fi <<'EOF'", "while true; do osascript; done <<'EOF'",
                     "for i in 1; do osascript; done <<'EOF'", "{ echo a; case x in x) true;; esac; osascript; } <<'EOF'"):
            self.check([(head + script, 'osascript')])
        self.passes(["{ cat; } <<'EOF'" + script + "\nosascript -e 'display notification \"hi\"'",
                     "if true; then cat; fi <<'EOF'" + script + "\nosascript -e 'display notification \"hi\"'",
                     "{ cat <<'EOF'; } | cat" + script + "\nosascript -e 'display notification \"hi\"'"])

    def test_glob_groups_in_a_row_or_with_spaces_are_globs(self):
        # Found in round 6: `!(a)!(b)` read the second group as a subshell and `!(a b)` was no candidate at all.
        self.check([('rm -rf !(a)!(b) /tmp', ROOT_LEVEL), ('rm -rf !(a)(b) /tmp', ROOT_LEVEL), ('rm -rf *(a)*(b) /tmp', ROOT_LEVEL),
                    ('rm -rf !(a b) /tmp', ROOT_LEVEL), ('!(pkill -f gate)', 'TaskStop')], background=True)
        self.passes(['ls !(a b)', 'echo x; (cd /a; ls)'], background=True)

    def test_a_word_that_ends_in_a_brace_or_starts_with_a_keyword_is_no_separator_or_keyword(self):
        # Found in round 7: `${x}`, `{a,b}` and find's `{}` read as a closing brace, `if=1` and `case.sh` as keywords, a bare `()`
        # of `f()(pkill -f gate)` as a glob, and group_heredocs did not take `in esac` or `fi esac` as an end.
        self.check([('rm -rf {a,b} !(keep) /tmp', ROOT_LEVEL), ('rmdir ${d} !(keep) .', 'working directory'),
                    ('cat {a,b} !(keep) > out <<EOF\nhi\nEOF', 'Write tool'), ('rmdir $(echo ${x} case) .', 'working directory'),
                    ('rmdir $(case=1) .', 'working directory'), ('f()(sfltool dumpbtm)', 'sfltool'), ('f()(rm -rf /tmp)', ROOT_LEVEL),
                    ('f()(cat > f <<EOF\nhi\nEOF\n)', 'Write tool'),
                    ("{ echo ${x} if; osascript; } <<'EOF'\ntell application \"Finder\" to quit\nEOF", 'osascript'),
                    ("{ if=1; osascript; } <<'EOF'\ntell application \"Finder\" to quit\nEOF", 'osascript'),
                    ("{ case x in esac; osascript; } <<'EOF'\ntell application \"Finder\" to quit\nEOF", 'osascript'),
                    ("{ if true; then :; fi; case x in x) :;; esac; osascript; } <<'EOF'\ntell application \"Finder\" to quit\nEOF",
                     'osascript')])
        self.check([('echo $(echo ${x} case); make gate &', 'background'), ('echo $(case=1); make gate &', 'background'),
                    ('f()(pkill -f gate)', 'TaskStop')], background=True)
        self.passes(['find . -exec ls {} +', 'echo ${x} !(keep)', 'f() { ls; }'])

    def test_a_brace_after_a_keyword_runs_its_command_and_a_bang_waits_only_as_a_command(self):
        self.check([('if true; then {rm -rf /tmp}; fi', ROOT_LEVEL), ('! {rm -rf /tmp}', ROOT_LEVEL),
                    ('for i in 1; do {pkill -f gate}; done', 'TaskStop'), ('make a & echo ! wait', 'wait')], background=True)
        self.passes(['make a & ! wait', 'make a & if ! wait; then :; fi'], background=True)

    def test_a_second_glob_group_or_a_substitution_before_one_is_no_subshell_and_no_separator(self):
        # Found in round 8: `!(b)` after `!(a)` looked back to the `)` of the first group, file_heredoc() blanked glob groups
        # before the substitutions in front of them, and `{case}` or `{if}` in a substitution opened a keyword frame.
        self.check([('rm -rf !(keep1) !(keep2) /tmp', ROOT_LEVEL), ('rm -rf dir/!(a) !(b) /tmp', ROOT_LEVEL),
                    ('rm -rf *(a) !(b) /tmp', ROOT_LEVEL), ('rmdir !(a) !(b) .', 'working directory'),
                    ('cat !(a) !(b) > f <<EOF\nhi\nEOF', 'Write tool'), ('tee !(a) !(b) f <<EOF\nhi\nEOF', 'Write tool'),
                    ('cat $(echo a) !(keep) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('cat <(sort a) !(keep) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('cat `echo a` !(keep) > f <<EOF\nhi\nEOF', 'Write tool'),
                    ('tee $(echo a) !(keep) f <<EOF\nhi\nEOF', 'Write tool'),
                    ('rmdir $(echo {case}) .', 'working directory'),
                    ("{ echo {if}; osascript; } <<'EOF'\ntell application \"Finder\" to quit\nEOF", 'osascript'),
                    ("if true; then echo {case} if=1; osascript; fi <<'EOF'\ntell application \"Finder\" to quit\nEOF",
                     'osascript')])
        self.check([('echo $(echo {case} esac); make gate &', 'background'), ('echo $(echo {case}); make gate &', 'background'),
                    ('echo $(echo {for} {while}); make gate &', 'background')], background=True)
        self.passes(['rm -rf !(a) !(b) {case}', 'echo {case} {if} !(a) !(b)', 'cat !(a) !(b) > /dev/null'])

    def test_a_loop_inside_a_loop_with_a_deadline_still_needs_its_own(self):
        # Found by the panel on 12-29: the outer loop's `timeout` excused the inner unbounded one.
        self.check([('while read -r h; do\n  until grep -q READY "$h.log"; do sleep 5; done\n  timeout 5 ssh "$h" true\ndone < hosts',
                     'agent-wait'),
                    ('while read -r h; do until grep -q READY "$h.log"; do sleep 5; done; echo deadline; done < hosts', 'agent-wait'),
                    ('if while true; do sleep 5; done; then :; fi', 'agent-wait')])
        self.passes(['while read -r h; do until timeout 60 grep -q READY "$h.log"; do sleep 5; done; done < hosts'])

    def test_a_loop_closed_inside_parentheses_is_no_case_pattern(self):
        # Found in review of the panel fixes: `done)` ends a loop inside $( ... ) and ( ... ); a later timeout is no help.
        self.check([('r=$(until curl -sf localhost/health; do sleep 2; done)\ntimeout 300 make test', 'agent-wait'),
                    ('( while true; do sleep 5; done ); timeout 5 true', 'agent-wait'),
                    ('echo $(for i in 1; do until x; do sleep 1; done; done); echo deadline', 'agent-wait')])

    def test_an_ansi_c_string_is_decoded_before_a_removal_is_judged(self):
        self.check([("rm -rf $'\\x2ftmp'", ROOT_LEVEL), ("rm -rf $'\\057tmp'", ROOT_LEVEL), ("rmdir $'\\x2e'", RMDIR_CWD),
                    ("rm -rf $'\\u002ftmp'", ROOT_LEVEL), ("rm -rf $'/t\\155p'", ROOT_LEVEL)])
        self.passes(["rm -rf $'/a/b\\x2fc'", "echo $'\\x2ftmp'"])

    def test_a_group_redirect_or_pipe_after_a_closer_is_read_and_a_later_command_is_not_taken_for_it(self):
        self.check([("( cat <<'EOF' ) 2>/dev/null > out.txt\nhello\nEOF", 'Write tool'),
                    ("( cat <<'EOF' ) | tee out.txt\nhello\nEOF", 'Write tool'),
                    ("cat <<'EOF' | { tee out.txt; }\nhello\nEOF", 'Write tool'),
                    ("{ cat <<'EOF'; } 2>&1 >> log\nhello\nEOF", 'Edit tool')])
        self.passes(["( cat <<'EOF' ) && > /tmp/done.flag\nreport\nEOF", "{ cat <<'EOF'; } && > /tmp/done.flag\nreport\nEOF",
                     "( cat <<'EOF' ); tee out.txt < in\nreport\nEOF", "( cat <<'EOF' ) | tee /dev/null\nreport\nEOF"])

    def test_a_script_of_a_shell_dash_c_is_checked_for_a_file_heredoc_and_a_glob_before_dotdot(self):
        self.check([("bash -c 'cat > f <<EOF\nhi\nEOF'", 'Write tool'), ("sh -c 'cat >> f <<EOF\nhi\nEOF'", 'Edit tool'),
                    ("ssh host bash -lc 'ls a/*/../b'", 'glob'), ("bash -c 'ls a/*/../b'", 'glob'),
                    ("bash -c \"sh -c 'cat > f <<EOF\nhi\nEOF'\"", 'Write tool')])
        self.passes(["bash -c 'cat <<EOF\nhi\nEOF'", "bash -c 'ls a/b/../c'"])

    def test_a_dollar_run_before_a_quote_is_read_the_same_by_both_quote_readers(self):
        # Found by the panel: mask() read `$$'` as a pid and a quote, quote_contexts() as an ANSI-C quote, so a phantom
        # heredoc swallowed the lines after it.
        text = "echo $$'a\\' ; echo ' \"$(cat <<EOF'\n%s\necho '\nEOF\n'"
        self.check([(text % 'pkill -f gate', 'TaskStop')], background=True)
        self.check([(text % 'while true; do sleep 1; done', 'agent-wait')])

    def test_an_escaped_dollar_before_a_quote_is_no_pid_run(self):
        # Found in review of the panel fixes: `\\$$'` is a plain $ and a pid, then a quote.
        text = "echo \\$$'\\' \"$(cat <<EOF)\" '\n%s\nEOF\n'"
        self.check([(text % 'pkill -f gate', 'TaskStop')], background=True)
        self.check([(text % 'rm -rf /tmp', ROOT_LEVEL)])

    def test_a_lone_open_paren_on_the_line_before_makes_no_arithmetic_of_the_next(self):
        self.check([("(\n(cat <<'EOF' > out.txt))\nhi\nEOF", 'Write tool')])
        opens, closes = ' '.join(['(1'] * 9), ' '.join([')'] * 9)  # the outer (( survives a run of inner parentheses
        self.check([("echo $(( %s\n<< 2 %s ))\npkill -f gate\necho '\n2\n'" % (opens, closes), 'TaskStop')], background=True)

    def test_a_shift_over_several_lines_swallows_no_later_command(self):
        # Found by the panel: carried (( were merged, and the ( inside $(( was dropped.
        self.check([("echo $(( (1\n<< 2) ))\npkill -f gate\necho '\n2\n'", 'TaskStop'),
                    ("echo $(( 1 + $(( 2\n+ 3\n<< 4 ))\n<< 5 ))\npkill -f gate\necho '\n5\n'", 'TaskStop')], background=True)

    def test_a_named_descriptor_redirect_hides_no_command(self):
        self.check([('{fd}>/dev/null pkill -f gate', 'TaskStop')], background=True)
        self.check([('{fd}>/dev/null rm -rf /tmp', ROOT_LEVEL), ('{fd}>/dev/null sfltool dumpbtm', 'sfltool'),
                    ('{fd}>/dev/null cat > f <<EOF\nx\nEOF', 'Write tool')])

    def test_a_shell_name_in_an_assignment_or_after_echo_is_no_shell(self):
        self.passes(["podman run --rm -e SHELL=/bin/bash img pytest -c pytest.ini\necho 'rm -f $x'", "echo bash -c 'rm -rf /tmp'",
                     "printf '%s' sh -c 'rm -rf /tmp'"])

    def test_a_hash_after_a_subshell_is_a_comment_and_after_a_substitution_is_not(self):
        self.check([("(echo ok)#don't\nrm -rf /tmp", ROOT_LEVEL), ('echo $(echo a)#x; rm -rf /tmp', ROOT_LEVEL),
                    ("x=(a b)#y; rm -rf /tmp", ROOT_LEVEL)])
        self.passes(['(echo ok)#; rm -rf /tmp', '( (echo ok) )# rm -rf /tmp'])

    def test_an_arithmetic_and_a_disown_in_the_background(self):
        self.passes(['if (( flags & 1 )); then make gate; fi', '(( x &= 3 )); make gate'], background=True)
        self.check([('make a & disown; wait', 'background'), ('if true; then setsid make gate; fi', 'background'),
                    ('for i in 1; do nohup make gate; done', 'background')], background=True)
        self.passes(['make a & wait', 'if true; then nohup make a & wait; fi'], background=True)


if __name__ == '__main__':
    unittest.main()
