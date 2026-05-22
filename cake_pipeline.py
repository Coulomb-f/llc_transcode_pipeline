#!/usr/bin/env python3

import os
import sys
import subprocess
import argparse
import json
import logging
import re
from pathlib import Path
import questionary

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger('Pipeline')

# -----------------------------------------------------------------------------
# Configuration Management
# -----------------------------------------------------------------------------

def load_json(filepath):
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to load {filepath}: {e}")
        return None

def setup_config():
    script_dir = Path(__file__).resolve().parent
    transcode_config_path = script_dir / 'transcode_config.json'
    
    if not transcode_config_path.exists():
        logger.info(f"Generating default transcode config at {transcode_config_path}")
        default_config = {
            "default": {
                "cq": 38,
                "fps": None
            },
            "GoPro": {
                "cq": 38,
                "fps": 60
            },
            "Samsung": {
                "cq": 38,
                "fps": 30
            },
            "Sony": {
                "cq": 35,
                "fps": 24
            }
        }
        with open(transcode_config_path, 'w', encoding='utf-8') as f:
            json.dump(default_config, f, indent=4)
        return default_config
    else:
        return load_json(transcode_config_path)

# -----------------------------------------------------------------------------
# FFprobe Utility
# -----------------------------------------------------------------------------

def probe_video(file_path):
    """Uses ffprobe to extract video information."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,codec_name,color_space,color_transfer,color_primaries",
        "-show_entries", "format=duration",
        "-show_entries", "format_tags=model,make,com.android.capture.fps:stream_tags=model,make",
        "-of", "json",
        str(file_path)
    ]
    
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        
        if not data.get("streams"):
            return None
            
        stream = data["streams"][0]
        
        # Calculate actual FPS
        fps_str = stream.get("r_frame_rate", "0/0")
        num, den = map(int, fps_str.split('/'))
        fps = round(num / den) if den != 0 else 0
        
        
        format_tags = data.get("format", {}).get("tags", {})
        stream_tags = stream.get("tags", {})
        
        return {
            "width": stream.get("width"),
            "height": stream.get("height"),
            "fps": fps,
            "codec": stream.get("codec_name"),
            "color_space": stream.get("color_space"),
            "color_transfer": stream.get("color_transfer"),
            "color_primaries": stream.get("color_primaries"),
            "make": format_tags.get("make") or stream_tags.get("make"),
            "model": format_tags.get("model") or stream_tags.get("model"),
            "capture_fps": format_tags.get("com.android.capture.fps")
        }
    except Exception as e:
        logger.warning(f"FFprobe failed for {file_path}: {e}")
        return None

# -----------------------------------------------------------------------------
# Regex Filename Parsing
# -----------------------------------------------------------------------------

def parse_filename(filename, regex_pattern):
    import re
    cleaned = re.sub(r'__\((?P<time>\d{2}-\d{2}-\d{2})\)--', r'__\g<time>--', filename)
    match = re.match(regex_pattern, cleaned)
    if match:
        return match.groupdict()
    return None

# -----------------------------------------------------------------------------
# VIP Trimmer
# -----------------------------------------------------------------------------

def process_vip_clips(file_path, clips_file, args):
    if not clips_file.exists():
        return
        
    logger.info(f"[VIP] Extracting segments using {clips_file.name} for {file_path.name}")
    
    with open(clips_file, 'r', encoding='utf-8') as f:
        lines = f.readlines()
        
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line or '-' not in line:
            continue
            
        start, end = line.split('-')
        start = start.strip()
        end = end.strip()
        
        if not start or not end:
            continue
            
        out_dir = file_path.parent / file_path.stem
        if not getattr(args, 'dry_run', False):
            out_dir.mkdir(parents=True, exist_ok=True)
        vip_name = out_dir / f"{file_path.stem}_vip-{i}{file_path.suffix}"
        
        # We assume the selection lands close to an i-frame
        # Using -ss as input option for fast seeking, then stream copy
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-ss", start,
            "-to", end,
            "-i", str(file_path),
            "-c", "copy",
            "-map", "0:v",
            "-map", "0:a",  # Audio required as per user
            "-map_metadata", "0",
            "-movflags", "+faststart",
            "-hide_banner", "-loglevel", "error",
            str(vip_name)
        ]
        
        logger.info(f"  > VIP {i}: {start} to {end} -> {vip_name.name}")
        try:
            if getattr(args, 'dry_run', False):
                logger.info(f"  [DRY RUN] Would run: {' '.join(cmd)}")
            else:
                subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as e:
            logger.error(f"  > Failed to extract VIP {i}: {e}")

# -----------------------------------------------------------------------------
# Transcoder Engine
# -----------------------------------------------------------------------------

def is_samsung_slowmo(probe_data, brand, filename=""):
    fps = probe_data.get("fps", 0) if probe_data else 0
    capture_fps_str = probe_data.get("capture_fps") if probe_data else None
    
    # Identify true slow-mo: presentation is ~30fps, but it has a slowmo tag or high capture_fps
    is_30fps = (fps in [29, 30])
    has_slowmo_indicator = False
    
    if capture_fps_str:
        try:
            capture_fps = float(capture_fps_str)
            if capture_fps >= 119.0:
                has_slowmo_indicator = True
        except ValueError:
            pass
            
    if "_regular" in filename.lower() or "slowmo" in filename.lower():
        has_slowmo_indicator = True
        
    if brand == "Samsung" and is_30fps and has_slowmo_indicator:
        return True
    return False

def transcode_video(file_path, probe_data, brand, profile_key, config, args, conform_slowmo=False, custom_out_dir=None):
    do_conform = conform_slowmo
    # Determine if we should use HandBrake
    hb_preset = getattr(args, 'hb_preset', None)
    use_handbrake = False
    
    if hb_preset:
        use_handbrake = True
    else:
        # Check config for explicit cq or fps overrides
        has_cq = getattr(args, 'cq', None) is not None
        has_fps = getattr(args, 'fps', None) is not None
        
        if has_cq or has_fps:
            use_handbrake = False
        else:
            use_handbrake = True
            hb_preset = "4khbk"  # Default fallback
            
    out_suffix = f"_{hb_preset}" if use_handbrake else "_av1"
    if do_conform:
        out_suffix = "_conformed"
        use_handbrake = False # Never use handbrake for slowmo conformation
        
    if custom_out_dir:
        out_dir = custom_out_dir
    else:
        clips_file = file_path.with_suffix('.clips.txt')
        if clips_file.exists():
            out_dir = file_path.parent / file_path.stem
        else:
            out_dir = file_path.parent
    if not getattr(args, 'dry_run', False):
        out_dir.mkdir(parents=True, exist_ok=True)
    final_name = out_dir / f"{file_path.stem}{out_suffix}.mp4"
    
    if final_name.exists():
        logger.info(f"Target {final_name.name} already exists. Skipping.")
        return True

    # Check for SlowMo Conformation
    if do_conform:
        target_fps = 120 # fallback
        capture_fps_str = probe_data.get("capture_fps") if probe_data else None
        if capture_fps_str:
            try:
                if float(capture_fps_str) >= 239.0:
                    target_fps = 240
                elif float(capture_fps_str) >= 119.0:
                    target_fps = 120
            except ValueError:
                pass
        elif "240" in file_path.name:
            target_fps = 240
            
        logger.info(f"[SLOWMO] Conforming Samsung 30fps video to {target_fps}fps real-time: {file_path.name}")
        
        # Definitive Audio Logic: 12000 * (Target / 30)
        # 120fps -> 48000, 240fps -> 96000
        speed_factor = target_fps / 30.0
        target_rate = int(12000 * speed_factor)
        
        bsf = f"setts=ts=N/({target_fps}*TB)"
        af = f"asetrate={target_rate},aresample=48000"
        
        # Output as .mov for lossless PCM audio support
        final_name_mov = out_dir / f"{file_path.stem}{out_suffix}.mov"
            
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-i", str(file_path),
            "-map", "0:v",
            "-map", "0:a", # Audio required
            "-c:v", "copy",
            "-bsf:v", bsf,
            "-af", af,
            "-c:a", "pcm_s16le",
            "-hide_banner", "-loglevel", "warning",
            str(final_name_mov)
        ]
        
        try:
            if getattr(args, 'dry_run', False):
                logger.info(f"  [DRY RUN] Would conform SlowMo: {' '.join(cmd)}")
                return True
            else:
                subprocess.run(cmd, check=True)
                logger.info(f"  > Success: {final_name_mov.name}")
                return True
        except subprocess.CalledProcessError as e:
            logger.error(f"  > Failed to conform SlowMo video: {e}")
            return False

    # Standard AV1 Encoding
    logger.info(f"[TRANSCODE] Encoding {file_path.name} to AV1")
    
    target_cq = getattr(args, 'cq', 38) if getattr(args, 'cq', None) is not None else 38
    target_fps = getattr(args, 'fps', None)
    
    vf_list = []
    
    # FPS blending or adjustment
    input_fps = probe_data.get("fps", 0) if probe_data else 0
    if target_fps and target_fps != input_fps:
        if target_fps == 30 and input_fps >= 59:
            mix_frames = int(input_fps / target_fps)
            if mix_frames > 1:
                vf_list.append(f"tmix=frames={mix_frames},fps={target_fps}")
        else:
            vf_list.append(f"fps={target_fps}")
            
    # 4K Constraint (shrink if larger, keep if same or smaller)
    vf_list.append("scale='min(3840,iw)':'min(2160,ih)'")
    
    vf_chain = ",".join(vf_list)
    
    color_args = []
    if probe_data:
        primaries = probe_data.get("color_primaries")
        transfer = probe_data.get("color_transfer")
        space = probe_data.get("color_space")

        # Override Sony's non-standard SDR mapping to regular Rec.709
        if brand == "Sony" and transfer == "iec61966-2-4":
            primaries = "bt709"
            transfer = "bt709"
            space = "bt709"

        if primaries:
            color_args.extend(["-color_primaries", primaries])
        if transfer:
            color_args.extend(["-color_trc", transfer])
        if space:
            color_args.extend(["-colorspace", space])

    if use_handbrake:
        logger.info(f"[TRANSCODE] Encoding {file_path.name} via HandBrakeCLI (Preset: {hb_preset})")
        preset_file = Path.home() / ".var/app/fr.handbrake.ghb/config/ghb/presets.json"
        
        cmd = [
            "HandBrakeCLI",
            "--preset-import-file", str(preset_file),
            "-Z", hb_preset,
            "-i", str(file_path),
            "-o", str(final_name)
        ]
        
        try:
            if getattr(args, 'dry_run', False):
                logger.info(f"  [DRY RUN] Would run HandBrakeCLI: {' '.join(cmd)}")
                return True
            else:
                subprocess.run(cmd, check=True)
                logger.info(f"  > Success: {final_name.name}")
                return True
        except subprocess.CalledProcessError as e:
            logger.error(f"  > Failed to encode video with HandBrake: {e}")
            return False
            
    else:
        # Try NVENC first, fallback to SVT-AV1
        def run_encode(encoder, extra_args):
            cmd = [
                "ffmpeg", "-nostdin", "-hwaccel", "cuda", "-y",
                "-i", str(file_path),
                "-hide_banner", "-loglevel", "warning", "-stats",
                "-map", "0:v",
                "-map", "0:a", # Audio is required
                "-vf", vf_chain,
                "-c:v", encoder,
                *extra_args,
                *color_args,
                "-profile:v", "main10",
                "-pix_fmt", "p010le",
                "-multipass", "fullres",
                "-spatial-aq", "1", "-temporal-aq", "1",
                "-rc-lookahead", "32", "-b_ref_mode", "each",
                "-tag:v", "av01",
                "-c:a", "libopus", "-b:a", "160k",
                "-map_metadata", "0",
                "-movflags", "+faststart+frag_keyframe+empty_moov",
                "-f", "mp4",
                str(final_name)
            ]
            if getattr(args, 'dry_run', False):
                logger.info(f"  [DRY RUN] Would run hardware encode: {' '.join(cmd)}")
                return subprocess.CompletedProcess(cmd, 0)
            return subprocess.run(cmd)
            
        nvenc_args = [
            "-rc", "vbr", "-cq", str(target_cq), "-b:v", "0",
            "-preset", "p7", "-tune", "hq"
        ]
        
        logger.info(f"  > Attempting hardware encode with av1_nvenc...")
        res = run_encode("av1_nvenc", nvenc_args)
        
        if res.returncode != 0:
            logger.warning(f"  > Hardware encode failed. Falling back to software libsvtav1...")
            svt_args = [
                "-crf", str(target_cq),
                "-preset", "4",
                "-svtav1-params", "tune=0:enable-overlays=1:scd=1"
            ]
            # Remove -hwaccel cuda for software fallback
            def run_software_encode():
                cmd = [
                    "ffmpeg", "-nostdin", "-y",
                    "-i", str(file_path),
                    "-hide_banner", "-loglevel", "warning", "-stats",
                    "-map", "0:v",
                    "-map", "0:a",
                    "-vf", vf_chain,
                    "-c:v", "libsvtav1",
                    *svt_args,
                    *color_args,
                    "-pix_fmt", "yuv420p10le",
                    "-c:a", "libopus", "-b:a", "160k",
                    "-map_metadata", "0",
                    "-movflags", "+faststart",
                    "-f", "mp4",
                    str(final_name)
                ]
                if getattr(args, 'dry_run', False):
                    logger.info(f"  [DRY RUN] Would run software encode: {' '.join(cmd)}")
                    return subprocess.CompletedProcess(cmd, 0)
                return subprocess.run(cmd)
                
            res_sw = run_software_encode()
            if res_sw.returncode == 0:
                logger.info(f"  > Success (Software): {final_name.name}")
                return True
            else:
                logger.error(f"  > Software encode also failed for {file_path.name}.")
                return False
        else:
            logger.info(f"  > Success (Hardware): {final_name.name}")
            return True

# -----------------------------------------------------------------------------
# Main Processing Loop
# -----------------------------------------------------------------------------

import shutil
import copy

def interactive_select(prompt_text, options):
    """Interactive prompt returning list of selected options using questionary."""
    import questionary
    try:
        selections = questionary.checkbox(
            prompt_text,
            choices=options
        ).ask()
        return selections if selections else []
    except Exception as e:
        logger.error(f"Interactive prompt error: {e}")
        return []

def main():
    parser = argparse.ArgumentParser(description="Unified Video Processing Pipeline")
    parser.add_argument("directory", type=str, help="Target directory containing video files")
    parser.add_argument("--cq", type=int, choices=range(1, 64), metavar="[1-63]", help="Target CQ level for AV1 encoding (e.g. 31 or 38). Overrides config.")
    parser.add_argument("--no-interactive", action="store_true", help="Skip the fzf interactive prompt.")
    parser.add_argument("--dry-run", action="store_true", help="Log actions without modifying files or running transcodes.")
    args = parser.parse_args()
    
    target_dir = Path(args.directory).resolve()
    
    if not target_dir.exists() or not target_dir.is_dir():
        logger.error(f"Directory does not exist: {target_dir}")
        sys.exit(1)
        
    if not target_dir.name.endswith("_editing"):
        new_dir = target_dir.with_name(f"{target_dir.name}_editing")
        logger.info(f"Renaming active directory to {new_dir}")
        if getattr(args, 'dry_run', False):
            logger.info(f"  [DRY RUN] Would rename directory to {new_dir}")
        else:
            target_dir.rename(new_dir)
            target_dir = new_dir
    
    script_dir = Path(__file__).resolve().parent
    manifest_path = script_dir / "archive_manifest.json"
    manifest = load_json(manifest_path)
    
    if not manifest:
        logger.error("Could not load archive_manifest.json")
        sys.exit(1)
        
    regex_pattern = manifest.get("conventions", {}).get("filename_pattern", {}).get("regex")
    config = setup_config()
    
    # --- Pass 1: Discovery & Grouping ---
    logger.info(f"Scanning files in {target_dir}...")
    candidate_files = []
    
    for file_path in target_dir.iterdir():
        if not file_path.is_file(): continue
        stem_lower = file_path.stem.lower()
        if stem_lower.endswith("_av1") or stem_lower.endswith("_conformed") or "_vip-" in stem_lower or "_cq" in stem_lower or "_4khbk" in stem_lower or "_arv" in stem_lower or file_path.suffix.lower() == ".txt":
            continue
        if file_path.suffix.lower() not in [".mp4", ".mkv", ".mov"]: continue
        
        parsed = parse_filename(file_path.name, regex_pattern)
        brand = "Unknown"
        device_name = ""
        if parsed:
            device = parsed.get("device")
            if device:
                device_name = device
                if "Hero" in device or "GX" in parsed.get("source_id", "") or "GoPro" in manifest.get("device_mapping", {}).get(device, ""):
                    brand = "GoPro"
                elif "Galaxy" in device or "Samsung" in manifest.get("device_mapping", {}).get(device, ""):
                    brand = "Samsung"
                elif "Sony" in device or "Sony" in manifest.get("device_mapping", {}).get(device, ""):
                    brand = "Sony"
                    
        if "OBS" in file_path.name.upper():
            brand = "OBS"
            
        probe_data = probe_video(file_path)
        
        # Metadata fallback
        if probe_data and not device_name:
            model = probe_data.get("model")
            make = probe_data.get("make")
            if model:
                device_name = str(model).replace(" ", "")
                if brand == "Unknown":
                    if make and "Samsung" in make:
                        brand = "Samsung"
                    elif make and "GoPro" in make:
                        brand = "GoPro"
                    elif make and "Sony" in make:
                        brand = "Sony"
                    elif "Galaxy" in str(model) or "SM-" in str(model):
                        brand = "Samsung"
                    elif "HERO" in str(model):
                        brand = "GoPro"
                    elif "ILCE" in str(model) or "Sony" in str(model):
                        brand = "Sony"
                        
        res = "Unknown"
        fps = "Unknown"
        codec = "Unknown"
        hdr_string = "SDR"
        
        if probe_data:
            res = f"{probe_data.get('width', '?')}x{probe_data.get('height', '?')}"
            fps = f"{probe_data.get('fps', '?')}"
            codec = probe_data.get("codec", "Unknown")
            
            # Parse HDR metadata
            ct = probe_data.get("color_transfer")
            cs = probe_data.get("color_space")
            if ct == "smpte2084":
                hdr_string = "HDR10"
            elif ct == "arib-std-b67":
                hdr_string = "HLG"
            elif cs == "bt2020nc":
                hdr_string = "HDR"
                
        device_string = brand
        if device_name:
            if brand == "Samsung":
                device_string = f"Samsung {device_name}"
            elif brand == "Sony":
                device_string = f"Sony {device_name}"
            elif brand == "GoPro":
                device_string = f"GoPro {device_name}"
            else:
                device_string = device_name
        is_slow = is_samsung_slowmo(probe_data, brand, file_path.name)
        profile_key = f"{device_string} ({codec} - {res} @ {fps}fps - {hdr_string})"
        if is_slow:
            profile_key += " [SlowMo]"
            
        # Use user-defined label from config if it exists
        display_key = config.get(profile_key, {}).get("label", profile_key)
        candidate_files.append((file_path, brand, probe_data, profile_key, device_name, display_key, is_slow))
        
    # --- Pass 2: Interactive Grouping ---
    groups = {}
    for item in candidate_files:
        file_path, brand, probe_data, profile_key, device_name, display_key, is_slow = item
        
        if display_key not in groups:
            groups[display_key] = {"key": profile_key, "files": [], "is_slow": is_slow}
        groups[display_key]["files"].append(item)
        
    # Update config file with any newly discovered profiles
    script_dir = Path(__file__).resolve().parent
    config_updated = False
    for display_key, group_data in groups.items():
        key = group_data["key"]
        if key not in config:
            config[key] = {}
            config_updated = True
            
    if config_updated and not args.no_interactive:
        with open(script_dir / 'transcode_config.json', 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=4)
            
    group_overrides = {}
    if groups and not args.no_interactive and not args.cq:
        from pick import pick
        
        display_keys = list(groups.keys())
        
        while True:
            main_options = []
            for display in display_keys:
                override = group_overrides.get(display)
                if override is not None:
                    if override.get("skip"):
                        main_options.append(f"=> {display} (Skipped)")
                    elif override.get("slowmo_action"):
                        main_options.append(f"=> {display} (Configured: {override['slowmo_action'].capitalize()})")
                    elif not override:
                        main_options.append(f"=> {display} (Default)")
                    else:
                        ov_str = ", ".join(f"{k.upper()} {v}" for k, v in override.items())
                        main_options.append(f"=> {display} (Configured: {ov_str})")
                else:
                    main_options.append(f"=> {display} (Pending)")
                    
            main_options.append("=> Start Processing (Skip Pending)")
            main_options.append("=> Start Processing all using Default Profile")
            
            title = "Choose a profile to configure (Arrows to move, Enter to select)"
            selected_main, idx = pick(main_options, title, multiselect=False)
            
            if selected_main == "=> Start Processing all using Default Profile":
                for disp, g_data in groups.items():
                    if group_overrides.get(disp) is None:
                        if g_data.get("is_slow"):
                            group_overrides[disp] = {"slowmo_action": "conform"}
                        else:
                            group_overrides[disp] = {}
                break
            elif selected_main == "=> Start Processing (Skip Pending)":
                break
                
            display = display_keys[idx]
            group_data = groups[display]
            key = group_data["key"]
            items = group_data["files"]
            
            title_sub = f"Profile Group: {display}\n"
            if display != key:
                title_sub += f"  (Profile: {key})\n"
            for item in items[:5]:
                title_sub += f"  - {item[0].name}\n"
            if len(items) > 5:
                title_sub += f"  - ... and {len(items)-5} more\n"
            override = {}
            if group_data.get("is_slow"):
                title_sub += f"\nSelect action for {display} (Arrows to move, Enter to select)"
                sub_options = [
                    "Yes (Conform Main & Clips)",
                    "Conform Clips Only (Skip Main)",
                    "No (Transcode Normally)",
                    "Skip Group"
                ]
                selected_option, _ = pick(sub_options, title_sub, multiselect=False, default_index=0)
                
                if selected_option == "Skip Group":
                    override["skip"] = True
                elif selected_option.startswith("Conform Clips Only"):
                    override["slowmo_action"] = "conform_clips_only"
                elif selected_option.startswith("Yes"):
                    override["slowmo_action"] = "conform"
                elif selected_option.startswith("No"):
                    override["slowmo_action"] = "transcode"
            else:
                group_fps = 0
                for item in items:
                    probe_data = item[2]
                    fps_val = probe_data.get("fps", 0) if probe_data else 0
                    if fps_val > group_fps:
                        group_fps = fps_val

                title_sub += f"\nSelect overrides for {display} (Space to toggle, Enter to confirm)"
                sub_options = [
                    "Skip Group",
                    "HandBrake 4K (Default, 4khbk)",
                    "HandBrake FHD (arvhbk)",
                    "FFmpeg CQ 38",
                    "FFmpeg CQ 31",
                ]
                if group_fps >= 60:
                    sub_options.append("FFmpeg FPS 30")
                if group_fps >= 120:
                    sub_options.append("FFmpeg FPS 60")
                
                error_msg = ""
                while True:
                    display_title = title_sub + error_msg
                    selections = pick(sub_options, display_title, multiselect=True, min_selection_count=0)
                    selected_opts = [sel[0] for sel in selections]
                    
                    if "Skip Group" in selected_opts and len(selected_opts) > 1:
                        error_msg = "\n\n[!] ERROR: Cannot select 'Skip Group' alongside other options. Please try again."
                        continue
                        
                    if any("HandBrake" in opt for opt in selected_opts) and any(opt.startswith("FFmpeg") for opt in selected_opts):
                        error_msg = "\n\n[!] ERROR: Cannot mix HandBrake presets with FFmpeg overrides. Please try again."
                        continue
                        
                    if "HandBrake FHD (arvhbk)" in selected_opts and "HandBrake 4K (Default, 4khbk)" in selected_opts:
                        error_msg = "\n\n[!] ERROR: Cannot select multiple HandBrake presets. Please try again."
                        continue
                        
                    break
                
                if "Skip Group" in selected_opts:
                    override["skip"] = True
                elif "HandBrake 4K (Default, 4khbk)" in selected_opts:
                    override["hb_preset"] = "4khbk"
                elif "HandBrake FHD (arvhbk)" in selected_opts:
                    override["hb_preset"] = "arvhbk"
                else:
                    for sel in selected_opts:
                        if sel.startswith("FFmpeg CQ"):
                            override["cq"] = int(sel.replace("FFmpeg CQ ", ""))
                        elif sel.startswith("FFmpeg FPS"):
                            override["fps"] = int(sel.replace("FFmpeg FPS ", ""))
            
            group_overrides[display] = override
            
            if key not in config:
                config[key] = {}
    else:
        for disp, g_data in groups.items():
            if g_data.get("is_slow"):
                group_overrides[disp] = {"slowmo_action": "conform"}
            else:
                group_overrides[disp] = {}
                
    # --- Pass 3: Execution ---
    logger.info("Starting processing...")
    
    # Process Transcodes and Conformations
    for display, group_data in groups.items():
        override = group_overrides.get(display)
        if override is None or override.get("skip"):
            logger.info(f"--- Skipping group: {display} ---")
            continue
            
        key = group_data["key"]
        items = group_data["files"]
        is_slow = group_data.get("is_slow")
        
        for file_path, brand, probe_data, profile_key, device_name, display_key, is_slow_item in items:
            logger.info(f"--- Processing: {file_path.name} ---")
            
            current_args = argparse.Namespace(**vars(args))
            if "cq" in override: current_args.cq = override["cq"]
            if "hb_preset" in override: current_args.hb_preset = override["hb_preset"]
            if "fps" in override: current_args.fps = override["fps"]
            
            clips_file = find_clips_file(file_path)
            
            success = True
            if is_slow and override.get("slowmo_action") in ["conform", "conform_clips_only"]:
                if clips_file:
                    process_vip_clips(file_path, clips_file, current_args)
                    out_dir = file_path.parent / file_path.stem
                    vip_clips = list(out_dir.glob(f"{file_path.stem}_vip-*{file_path.suffix}"))
                    for vip_clip in vip_clips:
                        logger.info(f"  > Conforming VIP clip: {vip_clip.name}")
                        clip_success = transcode_video(vip_clip, probe_data, brand, profile_key, config, current_args, conform_slowmo=True, custom_out_dir=out_dir)
                        if not clip_success:
                            success = False
                        if not getattr(args, 'dry_run', False) and clip_success:
                            vip_clip.unlink()
                            
                if override.get("slowmo_action") == "conform":
                    if not transcode_video(file_path, probe_data, brand, profile_key, config, current_args, conform_slowmo=True):
                        success = False
                else:
                    logger.info(f"  > Skipping main file conformation for {file_path.name}")
            else:
                if clips_file:
                    process_vip_clips(file_path, clips_file, current_args)
                if not transcode_video(file_path, probe_data, brand, profile_key, config, current_args, conform_slowmo=False):
                    success = False
                    
            if success:
                archive_original(file_path, brand, device_name, target_dir, args)
            else:
                logger.error(f"  [!] Pipeline failed for {file_path.name}. Original file will NOT be archived.")
            
    logger.info("Pipeline execution completed.")

def find_clips_file(file_path):
    clips_file = file_path.with_suffix('.clips.txt')
    if not clips_file.exists():
         clips_file = file_path.parent / f"{file_path.stem}_clips.txt"
    return clips_file if clips_file.exists() else None

def archive_original(file_path, brand, device_name, target_dir, args):
    archive_prefix = brand.lower()
    if brand == "Samsung" and device_name:
        archive_prefix = device_name.lower()
    elif brand == "Unknown" and device_name:
        archive_prefix = device_name.lower()
        
    archive_folder = f"_{archive_prefix}_originals"
    if not archive_folder: return

    mirror_dir = target_dir.parent / archive_folder.strip("/")
    clips_file = find_clips_file(file_path)

    logger.info(f"  > Archiving original to {mirror_dir.name}")
    if getattr(args, 'dry_run', False):
        logger.info(f"  [DRY RUN] Would move {file_path.name} to {mirror_dir}")
        if clips_file:
            logger.info(f"  [DRY RUN] Would move {clips_file.name} to {mirror_dir}")
    else:
        mirror_dir.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.move(str(file_path), mirror_dir / file_path.name)
        if clips_file:
            shutil.move(str(clips_file), mirror_dir / clips_file.name)

if __name__ == "__main__":
    main()
