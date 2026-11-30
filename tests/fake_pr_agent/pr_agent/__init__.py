"""A stand-in for the pr-agent package, which the run and review tests install into a virtual environment.

The tests copy this directory and pr_agent-0.51.0.dist-info beside it into
the site-packages of a virtual environment, so that environment's Python
imports pr_agent and reports pr-agent 0.51.0 as installed. The command line
is pr_agent/cli.py.
"""
