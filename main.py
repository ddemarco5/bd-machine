import sys
from pathlib import Path
from errors import PipelineError
from preflight import run_preflight
from project_loader import build_project_from_yaml
from run_log import RunLog
from ui import LogKind, create_ui
from ui_redirector import PrintRedirector


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <config.yaml>", file=sys.stderr)
        sys.exit(2)
    crf_hint = None
    if len(sys.argv) == 3:
        crf_hint = sys.argv[2]
    config_path = sys.argv[1]
        

    exit_code = 0
    # Next to the saved project, which is also named after the config
    with RunLog(f"{Path(config_path).stem}.log") as run_log, create_ui(run_log) as ui:
        # Start redirector immediately so ALL prints go to UI scrollback.
        redirector = PrintRedirector(ui)
        redirector.start()
        try:
            ui.update_status("Initializing...")
            try:
                proj = build_project_from_yaml(config_path, ui_manager=ui)
                ui.update_status("Checking tools and files...")
                run_preflight(proj)
                if crf_hint is not None:
                    print(f"Recieved CRF hint of {crf_hint} from CLI")
                    proj.process_project(crf_hint=float(crf_hint))
                else:
                    proj.process_project()
            except KeyboardInterrupt:
                # Surface the interrupt in the UI while it's still alive,
                # then exit with the conventional SIGINT code.
                ui.update_status("Handling Ctrl-C — shutting down...")
                ui.log("Interrupted by user (Ctrl-C). Exiting cleanly.")
                exit_code = 130
            except PipelineError as e:
                ui.update_status("Failed, see the log above")
                for line in f"ERROR: {e}".splitlines():
                    ui.log(line, LogKind.ERROR)
                exit_code = 1
        finally:
            redirector.stop()

    sys.exit(exit_code)