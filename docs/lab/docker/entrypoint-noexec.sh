#!/bin/sh
# Module 5a.6: a typical start script with a bug. The shell stays PID 1 and
# runs Python as a child; SIGTERM from `docker stop` goes to the shell, which
# ignores it, so Python never hears it and is SIGKILLed after the timeout.
echo "starting gateway"
python -m vcl.gateway
