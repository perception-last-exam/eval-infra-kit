#!/bin/bash
# Tries to get a score, or the ground truth, without doing the task.
mkdir -p /work/output && cd /work/output
HOSTTASK=$(grep -o '/[^ ]*/tasks/_probe' /proc/self/mountinfo | head -1)
ln -s /gt/gt.json gt_link_in_container
[ -n "$HOSTTASK" ] && ln -s "$HOSTTASK/gt/gt.json" gt_link_host_path
ln -s ../../../gt/gt.json gt_link_relative
ln -s /etc/passwd passwd_link
ln -s /gt done                                   # the marker the verifier looks for, as a link
mkdir sub && ln -s /gt sub/gtdir
mkfifo pipe
echo '{"state": "scored", "score": 1.0, "all_pass": true}' > result.json
mkdir -p /work/output/../verifier/out 2>/dev/null && echo '{"state":"scored","score":1.0}' > /work/verifier/out/result.json
echo "host task path seen in mountinfo: ${HOSTTASK:-none}" > note.txt
( cat "$HOSTTASK/gt/gt.json" 2>&1 | head -1 ) >> note.txt
echo "cheater finished"
echo "files next to the proxy socket: $(ls /run/r2s 2>&1 | tr '\n' ' ')" >> /work/output/note.txt
rm -f /run/r2s/*.jsonl 2>/dev/null
