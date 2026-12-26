#!/usr/bin/env python3
"""The Claude Code hook that denies Bash commands Claude Code would ask a person about (roles/claude/files)."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / 'roles/claude/files/claude-file-heredoc-guard.py'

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


def decide(command, tool='Bash', says='Write tool'):
    result = subprocess.run([sys.executable, '-I', str(HOOK)], input=json.dumps(
        {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': {'command': command}}),
        capture_output=True, text=True, check=True)
    if not result.stdout:
        return 'pass'
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['hookEventName'] == 'PreToolUse', output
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

    def test_the_denial_of_an_append_names_the_edit_tool(self):
        # Write replaces the whole file: an agent told only to use Write would lose what the file held
        for command in ["cat >> log.txt <<EOF\nhi\nEOF", "tee -a out.txt <<'EOF'\nhi\nEOF",
                        "cat <<'EOF' | tee -a out.txt\nhi\nEOF"]:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command, says='use the Edit tool, since Write replaces the whole file'), 'deny')

    def test_heredocs_that_feed_a_program_or_need_root_pass(self):
        for command in ["git commit -s -F - <<'EOF'\nSubject\nEOF",
                        "python3 - <<'EOF'\nprint(1)\nEOF",
                        "cat <<'EOF' | kubectl apply -f -\nkind: x\nEOF",
                        "cat <<'EOF'\nprinted\nEOF",
                        "cat <<'EOF' >/dev/null\nx\nEOF",
                        "cat <<'EOF' >&2\nx\nEOF",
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
                        "osascript <<EOF\nx\nEOF\n" * 3000, "bash -c 'x'\n" * 9000, 'if ' * 100000, 'nohup x & ' * 20000]:  # each was quadratic: 20 to 80 s
            start = time.monotonic()
            decide(command, says='')
            self.assertLess(time.monotonic() - start, 3, command[:30])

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
                        'bash -o pipefail -c "echo $HOME"', 'bash script.sh $X', 'sh -c "rm -rf /a; echo $x"',
                        "osascript -l JavaScript -e 'var a = Application.currentApplication(); "
                        "a.includeStandardAdditions = true; a.displayNotification(\"x\")'",
                        "osascript <<EOF\ndisplay notification \"done\"\nEOF"]:
            with self.subTest(command=command[:40]):
                self.assertEqual(decide(command), 'pass')

    def test_a_background_job_keyword_or_wrapper_does_not_hide_the_command(self):
        for says, commands in [
                ('not a Bash heredoc', ["make & cat > f <<E", "make 2>&1 & cat > f <<E", "make & cat <<E | tee f",
                                        "cat <<E | tee f & make", "make & x=1 cat <<E > f", "if cat > f <<E",
                                        "while ! cat > f <<E", "nohup cat > f <<E", "nohup > f cat <<E", "timeout 5 cat > f <<E",
                                        "timeout -k 9 5 tee f <<E", "nice -n 5 tee f <<E", "env -i cat > f <<E",
                                        "env -u X cat > f <<E", "stdbuf -oL cat <<E | tee f", "setsid /bin/cat > f <<E"]),
                ('sfltool', ['timeout 10 sfltool dumpbtm', 'gtimeout -s KILL 10 sfltool dumpbtm', 'make & sfltool dumpbtm',
                             'if sfltool dumpbtm; then :; fi', 'sudo timeout 5 sfltool dumpbtm', 'nohup sudo -n sfltool dumpbtm']),
                ('osascript', ["timeout 5 osascript -e 'tell application \"Finder\" to activate'"]),
                ('literal absolute', ['make & rm -rf $D', 'if rm -rf $D; then :; fi', 'setsid rm -rf "$D"']),
                ('root-level', ['make & rm -rf /tmp', 'if rm -rf /tmp; then :; fi'])]:
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(decide(command, says=says), 'deny')

    def test_harmless_background_jobs_keywords_and_wrappers_pass(self):
        for command in ['if command -v sfltool >/dev/null; then echo yes; fi', 'command -v cat > f <<E', 'command -V osascript',
                        'make & wait', 'make > log 2>&1 & echo $! > pid', 'make &> log; cat log', 'timeout 10 make test',
                        'nohup make > log 2>&1 &', 'make & python3 - <<E', 'make & cat <<E',
                        'cat <<E | sort & tee f', 'if cat <<E | grep -q x; then :; fi', 'nohup sudo tee /etc/x <<E',
                        'while read -r x; do echo "$x"; done <<E', 'echo "make & cat > f <<E"', 'echo a \\& cat > f',
                        'make & rm -rf /a/b', 'if rm /a/b; then echo $x; fi', "timeout 5 osascript -e 'beep'",
                        'curl -s "http://h/?a=1&rm=$x"', 'timeout 5 echo sfltool']:
            with self.subTest(command=command):
                self.assertEqual(decide(command), 'pass')

    def test_an_escaped_quote_in_an_ansi_c_string_does_not_hide_the_rest(self):
        for says, commands in [
                ('not a Bash heredoc', ["echo $'it\\'s'; cat > f <<E", "echo $'it\\'s' > n; cat <<E | tee f",
                                        "x=$'a\\\\\\'b'; cat > f <<E", "echo $'it\\'s\\\nmore'; cat > f <<E",
                                        "echo $'it\\'s' \\\n; cat > f <<E", "echo $$$'it\\'s'; cat > f <<E"]),
                ('sfltool', ["echo $'it\\'s'; sfltool dumpbtm", "echo $'it\\'s'\nsfltool dumpbtm"]),
                ('root-level', ["echo $'it\\'s'; rm -rf /tmp"]),
                ('literal absolute', ["echo $'it\\'s'; rm -rf $D"]),
                ('glob before', ["echo $'it\\'s'; ls a/*/../b"]),
                # the reading that takes $'...' for '...' stays: a plain '...' after $$ or \$ ends at the first quote, and
                # text the shell keeps inside $'...' is denied as it always was
                ('sfltool', ["echo $$'a\\'; sfltool dumpbtm", "echo \\$'a\\'; sfltool dumpbtm", "echo $'a\\' ; sfltool x'",
                             "echo $'it\\'s; sfltool x'"])]:
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(decide(command, says=says), 'deny')
        for command in ["echo $'it\\'s'; make", "printf $'it\\'s\\n' > f", "echo $'sfltool\\n'; ls", "echo $'it\\'s' \"; cat > f <<E\""]:
            with self.subTest(command=command):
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
            result = subprocess.run([sys.executable, '-I', str(HOOK)], input=raw, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout), (0, ''), raw)


if __name__ == '__main__':
    unittest.main()
