# PKL-Apps CLI

Lightweight command-line client for `pkl.smkn1wonosobo.sch.id`, designed for Termux (Android) and desktop terminals to submit GPS/camera attendance and manage daily internship journals without loading the web interface.

## Setup (Termux / Android)

1. Install Termux packages and Python dependencies:
   ```bash
   pkg update && pkg install python python-pillow termux-api
   pip install requests