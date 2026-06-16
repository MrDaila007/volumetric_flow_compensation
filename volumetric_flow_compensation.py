#!/usr/bin/env python3
"""
PrusaSlicer post-processing script for flow compensation by volumetric flow.

The script edits a generated G-code file in-place. It estimates volumetric flow
for positive extrusion moves and inserts M221 commands according to a user
defined curve, e.g. 0:94,1:96,2:98,4:100.
"""

import argparse
import math
import re
import sys
from pathlib import Path


PROCESSED_MARKER = "; Processed by volumetric flow compensation script"
DIRECTIVE_PREFIX = ";VFC:"
DEFAULT_CURVE = "0:94,1:96,2:98,4:100"


class GCodeState:
    def __init__(self):
        self.absolute_extrude = False
        self.position = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
        self.feedrate = None


class GCodeCommand:
    param_re = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))")

    def __init__(self, line):
        self.line = line
        self.code, self.comment = self._split_comment(line)
        self.stripped_code = self.code.strip()
        self.cmd = self._parse_cmd(self.stripped_code)
        self.params = {
            key.upper(): float(value)
            for key, value in self.param_re.findall(self.stripped_code)
        }

    @staticmethod
    def _split_comment(line):
        comment_pos = line.find(";")
        if comment_pos < 0:
            return line, ""
        return line[:comment_pos], line[comment_pos:]

    @staticmethod
    def _parse_cmd(code):
        if not code:
            return ""
        match = re.match(r"([A-Za-z]+)\s*([-+]?\d+)?", code)
        if not match:
            return ""
        letter, number = match.groups()
        return (letter + (number or "")).upper()

    def is_linear_move(self):
        return self.cmd in ("G0", "G1")


def parse_arguments():
    parser = argparse.ArgumentParser(
        description="Insert M221 flow multipliers based on estimated volumetric flow."
    )
    parser.add_argument("file_path", help="Path to the G-code file to process")
    parser.add_argument(
        "--curve",
        default=None,
        help=(
            "Comma-separated volumetric-flow curve in mm^3/s:flow-percent points. "
            f"Default: {DEFAULT_CURVE}. Can also be set with ;VFC:curve=..."
        ),
    )
    parser.add_argument(
        "--filament_diameter",
        type=float,
        default=None,
        help=(
            "Filament diameter in mm. Used when E values are linear mm. "
            "Default: 1.75. Can also be set with ;VFC:filament_diameter=..."
        ),
    )
    parser.add_argument(
        "--volumetric_e",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Treat E values as mm^3 instead of filament length in mm. "
            "Can also be set with ;VFC:volumetric_e=true."
        ),
    )
    parser.add_argument(
        "--change_threshold",
        type=float,
        default=None,
        help=(
            "Minimum M221 percent change required to emit a new command. "
            "Default: 0.5. Can also be set with ;VFC:change_threshold=..."
        ),
    )
    parser.add_argument(
        "--precision",
        type=int,
        default=None,
        help=(
            "Decimal places for M221 S values. Default: 1. "
            "Can also be set with ;VFC:precision=..."
        ),
    )
    parser.add_argument(
        "--min_extrusion",
        type=float,
        default=None,
        help=(
            "Ignore positive E deltas at or below this value. Default: 0.0001. "
            "Can also be set with ;VFC:min_extrusion=..."
        ),
    )
    parser.add_argument(
        "--reset_at_end",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Append M221 S100 after processing. Default: true. "
            "Can also be set with ;VFC:reset_at_end=true."
        ),
    )
    return parser.parse_args()


def parse_bool(value):
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Boolean value expected, got '{value}'")


def parse_gcode_directives(lines):
    directives = {}
    curve_points = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith(DIRECTIVE_PREFIX):
            continue

        payload = stripped[len(DIRECTIVE_PREFIX):].strip()
        if "=" not in payload:
            raise ValueError(
                f"Malformed directive '{stripped}'. Expected ;VFC:key=value"
            )
        key, value = payload.split("=", 1)
        key = key.strip().lower().replace("-", "_")
        value = value.strip()
        if not key:
            raise ValueError(f"Malformed directive '{stripped}': empty key")
        if key == "curve_point":
            curve_points.append(value)
            continue
        directives[key] = value
    return directives, curve_points


def value_from_cli_or_directive(cli_value, directives, key, default, convert):
    if cli_value is not None:
        return cli_value
    if key in directives:
        return convert(directives[key])
    return default


def parse_curve(curve_text):
    points = []
    for raw_point in curve_text.split(","):
        raw_point = raw_point.strip()
        if not raw_point:
            continue
        if ":" not in raw_point:
            raise ValueError(f"Curve point '{raw_point}' must use flow:percent syntax")
        flow_text, percent_text = raw_point.split(":", 1)
        flow = float(flow_text)
        percent = float(percent_text)
        if flow < 0:
            raise ValueError("Volumetric flow values must be non-negative")
        if percent <= 0:
            raise ValueError("Flow percent values must be positive")
        points.append((flow, percent))

    if len(points) < 2:
        raise ValueError("At least two curve points are required")

    points.sort(key=lambda item: item[0])
    for i in range(1, len(points)):
        if math.isclose(points[i - 1][0], points[i][0]):
            raise ValueError(f"Duplicate volumetric flow point: {points[i][0]}")
    return points


def interpolate_curve(points, flow):
    if flow <= points[0][0]:
        return points[0][1]
    if flow >= points[-1][0]:
        return points[-1][1]

    for i in range(1, len(points)):
        low_flow, low_percent = points[i - 1]
        high_flow, high_percent = points[i]
        if flow <= high_flow:
            ratio = (flow - low_flow) / (high_flow - low_flow)
            return low_percent + ratio * (high_percent - low_percent)

    return points[-1][1]


def move_delta(command, state):
    next_position = dict(state.position)
    for axis in "XYZ":
        if axis in command.params:
            next_position[axis] = command.params[axis]

    if state.absolute_extrude:
        next_position["E"] = command.params.get("E", state.position["E"])
        e_delta = next_position["E"] - state.position["E"]
    else:
        e_delta = command.params.get("E", 0.0)
        next_position["E"] = state.position["E"] + e_delta

    xyz_delta = {
        axis: next_position[axis] - state.position[axis]
        for axis in "XYZ"
    }
    return next_position, xyz_delta, e_delta


def estimate_move_time(command, state, xyz_delta, e_delta):
    feedrate = command.params.get("F", state.feedrate)
    if feedrate is None or feedrate <= 0:
        return None

    xyz_length = math.sqrt(sum(delta * delta for delta in xyz_delta.values()))
    if xyz_length > 0:
        move_length = xyz_length
    else:
        move_length = abs(e_delta)

    if move_length <= 0:
        return None

    return move_length / (feedrate / 60.0)


def update_state(command, state):
    if command.cmd == "M82":
        state.absolute_extrude = True
        return
    if command.cmd == "M83":
        state.absolute_extrude = False
        return
    if command.cmd == "G92" and "E" in command.params:
        state.position["E"] = command.params["E"]
        return

    if command.is_linear_move():
        next_position, _, _ = move_delta(command, state)
        state.position = next_position
        if "F" in command.params:
            state.feedrate = command.params["F"]


def format_percent(value, precision):
    text = f"{value:.{precision}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def process_lines(lines, curve, filament_diameter, volumetric_e, change_threshold,
                  precision, min_extrusion, reset_at_end):
    if any(line.startswith(PROCESSED_MARKER) for line in lines):
        raise RuntimeError(
            "The input file was already processed by volumetric flow compensation. "
            "Slice G-code again before reprocessing."
        )

    state = GCodeState()
    filament_area = math.pi * (filament_diameter / 2.0) ** 2
    current_percent = 100.0
    inserted_commands = 0
    min_flow = None
    max_flow = None
    output = [PROCESSED_MARKER + "\n"]

    for line in lines:
        command = GCodeCommand(line)

        if command.is_linear_move():
            next_position, xyz_delta, e_delta = move_delta(command, state)
            move_time = estimate_move_time(command, state, xyz_delta, e_delta)

            if e_delta > min_extrusion and move_time and move_time > 0:
                volume = e_delta if volumetric_e else e_delta * filament_area
                volumetric_flow = volume / move_time
                target_percent = interpolate_curve(curve, volumetric_flow)

                min_flow = volumetric_flow if min_flow is None else min(min_flow, volumetric_flow)
                max_flow = volumetric_flow if max_flow is None else max(max_flow, volumetric_flow)

                if abs(target_percent - current_percent) >= change_threshold:
                    output.append(
                        f"M221 S{format_percent(target_percent, precision)} "
                        f"; volumetric flow {volumetric_flow:.3f} mm^3/s\n"
                    )
                    current_percent = target_percent
                    inserted_commands += 1

            state.position = next_position
            if "F" in command.params:
                state.feedrate = command.params["F"]
        else:
            update_state(command, state)

        output.append(line)

    if reset_at_end and abs(current_percent - 100.0) >= change_threshold:
        output.append("M221 S100 ; reset volumetric flow compensation\n")
        inserted_commands += 1

    return output, inserted_commands, min_flow, max_flow


def process_file(args):
    path = Path(args.file_path)
    if not path.exists():
        raise RuntimeError(f"File '{args.file_path}' not found")

    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    directives, curve_points = parse_gcode_directives(lines)
    known_directives = {
        "curve",
        "curve_point",
        "filament_diameter",
        "volumetric_e",
        "change_threshold",
        "precision",
        "min_extrusion",
        "reset_at_end",
    }
    unknown_directives = sorted(set(directives) - known_directives)
    if unknown_directives:
        raise RuntimeError(
            "Unknown VFC directive(s): %s" % ", ".join(unknown_directives)
        )
    if args.curve is None and "curve" in directives and curve_points:
        raise RuntimeError(
            "Use either ;VFC:curve=... or repeated ;VFC:curve_point=..., not both"
        )

    if args.curve is not None:
        curve_text = args.curve
    elif curve_points:
        curve_text = ",".join(curve_points)
    else:
        curve_text = value_from_cli_or_directive(
            args.curve, directives, "curve", DEFAULT_CURVE, str
        )
    curve = parse_curve(curve_text)
    filament_diameter = value_from_cli_or_directive(
        args.filament_diameter, directives, "filament_diameter", 1.75, float
    )
    volumetric_e = value_from_cli_or_directive(
        args.volumetric_e, directives, "volumetric_e", False, parse_bool
    )
    change_threshold = value_from_cli_or_directive(
        args.change_threshold, directives, "change_threshold", 0.5, float
    )
    precision = value_from_cli_or_directive(
        args.precision, directives, "precision", 1, int
    )
    min_extrusion = value_from_cli_or_directive(
        args.min_extrusion, directives, "min_extrusion", 0.0001, float
    )
    reset_at_end = value_from_cli_or_directive(
        args.reset_at_end, directives, "reset_at_end", True, parse_bool
    )

    output, inserted_commands, min_flow, max_flow = process_lines(
        lines=lines,
        curve=curve,
        filament_diameter=filament_diameter,
        volumetric_e=volumetric_e,
        change_threshold=change_threshold,
        precision=precision,
        min_extrusion=min_extrusion,
        reset_at_end=reset_at_end,
    )

    with open(path, "w", encoding="utf-8") as f:
        f.writelines(output)

    if min_flow is None:
        print("No positive extrusion moves found. Nothing to compensate.")
    else:
        print(
            "Inserted %d M221 command(s). Volumetric flow range: %.3f-%.3f mm^3/s"
            % (inserted_commands, min_flow, max_flow)
        )
    if directives:
        print("Read VFC directive(s): %s" % ", ".join(sorted(directives)))
    if curve_points:
        print("Read %d VFC curve point directive(s)" % len(curve_points))


def main():
    args = parse_arguments()
    try:
        process_file(args)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
