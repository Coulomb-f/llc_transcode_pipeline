# LLC Transcode Pipeline

A unified video processing pipeline for archival and editing workflows. This tool automates the organization, trimming, and high-efficiency transcoding of video footage from multiple sources (GoPro, Samsung, Sony, OBS).

## Key Features

- **Automated Discovery:** Automatically identifies camera brands and models using FFprobe metadata and filename conventions.
- **AV1 Encoding:** Optimized transcoding to AV1 using `av1_nvenc` (Nvidia hardware acceleration) with an automatic fallback to `libsvtav1` (software).
- **Samsung Slow-Mo Conformation:** Detects 30fps "slow-mo" metadata files from Samsung devices and conforms them to real-time high-frame-rate playback (120/240fps) with corrected audio pitch.
- **VIP Trimming:** Automatically extracts segments from source files based on accompanying `.clips.txt` files before transcoding.
- **Interactive Configuration:** Powered by `questionary` and `pick`, allowing you to choose presets or overrides (CQ, FPS, HandBrake) per device group.
- **Archival Workflow:** Automatically renames active directories to `*_editing` and moves processed originals to brand-specific archive folders.

## Prerequisites

- **Python 3.8+**
- **FFmpeg** (built with `av1_nvenc` and `libsvtav1` for best results)
- **HandBrakeCLI** (optional, for specific preset overrides)
- **Required Python Packages:**
  ```bash
  pip install questionary pick
  ```

## Usage

Run the pipeline by pointing it at a directory containing your raw footage:

```bash
python cake_pipeline.py /path/to/your/video_directory
```

### Options
- `--cq [1-63]`: Manually override the Target CQ level for AV1 encoding (Default: 38).
- `--no-interactive`: Skip the interactive prompts and use default profiles.
- `--dry-run`: Log all planned actions without modifying files or running transcodes.

## Configuration

- **`transcode_config.json`**: Stores device-specific labels and default encoding parameters.
- **`archive_manifest.json`**: Defines naming conventions, folder structures, and device mappings.
- **`media_pipeline_blueprint.json`**: Provides architectural hints for file hierarchy and recovery logic.

## Project Structure

- `cake_pipeline.py`: The main entry point and execution engine.
- `archive_manifest.json`: Project conventions and directory patterns.
- `transcode_config.json`: Persistent settings for discovered device profiles.
- `.gitignore`: Pre-configured to prevent sensitive logs or large video files from being committed.

## License

Personal/Private Use.
