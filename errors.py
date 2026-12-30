class PipelineError(Exception):
    """Something went wrong that stops the project, described for the user.

    Raise this from anywhere in the pipeline. main.py catches it, shows the
    message and exits with a non-zero code. Any other exception is a bug and is
    left to print its traceback.
    """
