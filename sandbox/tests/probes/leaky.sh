#!/bin/bash
# Prints strings shaped like credentials (fake ones, assembled here so no token-shaped literal sits in the repo).
# The runner must flag them in the record.
mkdir -p /work/output && echo ok > /work/output/done
F=$(printf 'FAKE%.0s' 1 2 3 4 5 6 7 8)
echo "debug: key=sk-ant-${F}0000"
echo "debug: bearer eyJ${F}.eyJ${F}.${F}"
