"""Naive probe-to-file multilateration baseline.

Run from the repository root with:

    python misc/baseline.py Datasets/DS-B1

The input directory follows the server's format.  Only
``datacenters.csv``, ``servers-3party.csv``, ``measurements-3party.csv``,
and, optionally, ``solution.csv`` are used.  Frontend identities are
intentionally ignored: every measurement row becomes an observation from
the probe named in that row.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

# Make direct execution (`python misc/baseline.py ...`) use the repository
# package without requiring an installation step.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cdg_server.cdg_core.CloudServiceUtils import haversine
from cdg_server.cdg_core.data_classes import DataCenter, DataFile, ProbeClient
from cdg_server.cdg_core.parsers import (
    parse_datacenters,
    parse_measurements_3party,
    parse_servers_3party,
    parse_solution,
)


SPEED_OF_LIGHT_KM_PER_SECOND = 299_792.458
DEFAULT_PROPAGATION_SPEED_KM_PER_SECOND = SPEED_OF_LIGHT_KM_PER_SECOND * 4.0 / 9.0


@dataclass(frozen=True)
class Observation:
    probe: ProbeClient
    rtt_seconds: float


def _normalize_coordinates(coordinates: np.ndarray) -> tuple[float, float]:
    latitude, longitude = coordinates
    latitude = (latitude + 90.0) % 180.0 - 90.0
    longitude = (longitude + 180.0) % 360.0 - 180.0
    return latitude, longitude


def estimate_location(
    observations: list[Observation],
    propagation_speed_km_per_second: float,
) -> tuple[float, float]:
    """Estimate a target location from RTT observations.

    RTT is converted to a one-way distance using half the configured
    propagation speed.  Duplicate probe locations are retained because each
    input row is an intentionally independent observation.
    """
    if len(observations) < 2:
        raise ValueError("At least two probe observations are required")
    if propagation_speed_km_per_second <= 0:
        raise ValueError("Propagation speed must be positive")

    positions = np.array([observation.probe.coordinates for observation in observations])
    distances = np.array([
        observation.rtt_seconds * propagation_speed_km_per_second / 2.0
        for observation in observations
    ])
    loss_scale = max(float(np.max(distances)), 1.0)

    def loss_function(guess: np.ndarray) -> float:
        estimated_distances = np.array([haversine(guess, position) for position in positions])
        return float(np.sum(((estimated_distances - distances) / loss_scale) ** 2))

    initial_guess = positions[np.argmin(distances)]
    result = minimize(
        loss_function,
        initial_guess,
        method="Powell",
        options={"disp": False, "maxiter": 2_000},
    )
    if not result.success:
        raise RuntimeError(f"Multilateration failed: {result.message}")

    return _normalize_coordinates(result.x)


def load_observations(
    input_dir: str, datacenters: list[DataCenter]
) -> tuple[list[DataFile], dict[DataFile, list[Observation]]]:
    """Load all probe-to-file observations from a server-format dataset."""
    probes, frontends, data_files = parse_servers_3party(input_dir, datacenters)
    measurements = parse_measurements_3party(input_dir, probes, frontends, data_files)
    if measurements is False:
        raise ValueError("The measurement input does not match the server lists")

    probes_by_name = {probe.name: probe for probe in probes}
    observations_by_file: dict[DataFile, list[Observation]] = defaultdict(list)
    for (probe_name, _frontend_name, file_name), rtt in measurements.items():
        observations_by_file[next(file for file in data_files if file.name == file_name)].append(
            Observation(probes_by_name[probe_name], rtt)
        )

    return data_files, observations_by_file


def _nearest_datacenter(
    coordinates: tuple[float, float], datacenters: list[DataCenter]
) -> DataCenter:
    return min(datacenters, key=lambda datacenter: haversine(coordinates, datacenter.coordinates))


def run_baseline(
    input_dir: str,
    output_file: str,
    propagation_speed_km_per_second: float,
) -> None:
    datacenters, possible_datacenters = parse_datacenters(input_dir)
    data_files, observations_by_file = load_observations(input_dir, datacenters)

    solutions = None
    solution_path = os.path.join(input_dir, "solution.csv")
    if os.path.isfile(solution_path):
        solutions = parse_solution(input_dir, datacenters, data_files)

    output_rows = []
    for data_file in data_files:
        observations = observations_by_file.get(data_file, [])
        estimated = estimate_location(observations, propagation_speed_km_per_second)
        nearest = _nearest_datacenter(estimated, possible_datacenters or datacenters)
        true_datacenter = solutions.get(data_file) if solutions else None
        multilateration_error_km = (
            haversine(estimated, true_datacenter.coordinates)
            if true_datacenter is not None
            else None
        )
        nearest_datacenter_error_km = (
            haversine(nearest.coordinates, true_datacenter.coordinates)
            if true_datacenter is not None
            else None
        )
        output_rows.append({
            "file": data_file.name,
            "estimated_latitude": estimated[0],
            "estimated_longitude": estimated[1],
            "nearest_datacenter": nearest.name,
            "true_datacenter": true_datacenter.name if true_datacenter else "",
            "error_km": (
                nearest_datacenter_error_km
                if nearest_datacenter_error_km is not None
                else ""
            ),
            "multilateration_error_km": (
                multilateration_error_km
                if multilateration_error_km is not None
                else ""
            ),
        })

    output_directory = os.path.dirname(os.path.abspath(output_file))
    os.makedirs(output_directory, exist_ok=True)
    with open(output_file, "w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=output_rows[0].keys())
        writer.writeheader()
        writer.writerows(output_rows)

    nearest_errors = [row["error_km"] for row in output_rows if row["error_km"] != ""]
    multilateration_errors = [
        row["multilateration_error_km"]
        for row in output_rows
        if row["multilateration_error_km"] != ""
    ]
    print(f"Wrote {len(output_rows)} estimates to {output_file}")
    if nearest_errors:
        print("Nearest-Datacenter Mean error [km]:", f"{np.mean(nearest_errors):.2f}")
        print("Nearest-Datacenter Median error [km]:", f"{np.median(nearest_errors):.2f}")
        print("Nearest-Datacenter Max error [km]:", f"{np.max(nearest_errors):.2f}")
        print(
            "Nearest-Datacenter RMSE error [km]:",
            f"{np.sqrt(np.mean(np.square(nearest_errors))):.2f}",
        )
        if multilateration_errors:
            print(
                "Multilateration Mean error [km]:",
                f"{np.mean(multilateration_errors):.2f}",
            )
            print(
                "Multilateration Median error [km]:",
                f"{np.median(multilateration_errors):.2f}",
            )
            print(
                "Multilateration Max error [km]:",
                f"{np.max(multilateration_errors):.2f}",
            )
            print(
                "Multilateration RMSE error [km]:",
                f"{np.sqrt(np.mean(np.square(multilateration_errors))):.2f}",
            )
        successes = sum(
            row["nearest_datacenter"] == row["true_datacenter"]
            for row in output_rows
            if row["true_datacenter"]
        )
        attempts = sum(bool(row["true_datacenter"]) for row in output_rows)
        print(f"Success rate:\t\t\t{successes}/{attempts} ({100 * successes / attempts:.2f}%)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", help="Dataset directory in the server input format")
    parser.add_argument(
        "output_file",
        nargs="?",
        help="Output CSV path (default: INPUT_DIR/baseline-results.csv)",
    )
    parser.add_argument(
        "--propagation-speed-km-per-second",
        type=float,
        default=DEFAULT_PROPAGATION_SPEED_KM_PER_SECOND,
        help="Assumed propagation speed used to convert RTT to distance",
    )
    args = parser.parse_args()
    output_file = args.output_file or os.path.join(args.input_dir, "baseline-results.csv")
    run_baseline(args.input_dir, output_file, args.propagation_speed_km_per_second)


if __name__ == "__main__":
    main()
