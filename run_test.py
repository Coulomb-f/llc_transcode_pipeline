import pexpect
import sys

child = pexpect.spawn('python3 cake_pipeline.py /mnt/mx500/playground/pipeline_test/sandbox/Video/2026/03-March/03_editing', encoding='utf-8')
child.logfile = sys.stdout

child.expect('Choose a profile')
child.send('\r')
child.expect('Select overrides')
child.send('\r')
child.send('\x1b[A')
child.send('\r')
child.expect(pexpect.EOF, timeout=120)
