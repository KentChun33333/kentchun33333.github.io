#!/usr/bin/env bash
# Local controller for running Qwen3.8-27B post-training on Google Colab GPU
# via Google's official `google-colab-cli`, driven by `colab_config.env`.
#
# Usage:
#   ./scripts/colab_posttrain/run_on_colab.sh prepare
#   ./scripts/colab_posttrain/run_on_colab.sh usage
#   ./scripts/colab_posttrain/run_on_colab.sh start [--gpu A100]
#   ./scripts/colab_posttrain/run_on_colab.sh smoke [--auto-stop]
#   ./scripts/colab_posttrain/run_on_colab.sh train [--data path.jsonl.gz] [--auto-stop]
#   ./scripts/colab_posttrain/run_on_colab.sh pull
#   ./scripts/colab_posttrain/run_on_colab.sh status
#   ./scripts/colab_posttrain/run_on_colab.sh stop

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
TRAIN_SCRIPT="${SCRIPT_DIR}/train_qwen38_openfrontier.py"
PREP_SCRIPT="${SCRIPT_DIR}/prepare_dataset.py"
CONFIG_FILE="${COLAB_CONFIG:-${SCRIPT_DIR}/colab_config.env}"

# Defaults (overridden by colab_config.env, then by CLI flags)
COLAB_SESSION="qwen38-openfrontier"
COLAB_GPU="A100"
COLAB_HIGH_MEM="1"
MOUNT_DRIVE="1"
DRIVE_WORK_DIR="/content/drive/MyDrive/qwen38_lab"
AUTO_STOP="1"

STAGE="sft"
DATASET_ID="aimar00/OpenFrontier-10K"
PREP_MAX_SAMPLES="1000"
PREP_MIN_CHARS="64"
PREP_MAX_CHARS="14000"
PREP_SEED="3407"
KENTC_TRACES_GLOB=""
LOCAL_CURATED_DATA="artifacts/datasets/openfrontier_sft_1000.jsonl.gz"

MODEL_ID="unsloth/Qwen3.8-27B-unsloth-bnb-4bit"
ADAPTER_PATH=""
RESUME_FROM_CHECKPOINT="auto"
MAX_SEQ_LENGTH="4096"
MAX_STEPS="-1"
NUM_EPOCHS="1.0"
BATCH_SIZE="1"
GRAD_ACCUM="8"
LEARNING_RATE=""
LORA_R="16"
LORA_ALPHA="16"
SAVE_STEPS="50"
LOGGING_STEPS="5"
RESPONSES_ONLY="1"
HF_PUSH_REPO=""
EXPORT_GGUF=""

if [[ -f "${CONFIG_FILE}" ]]; then
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
fi

REMOTE_SCRIPT="/content/train_qwen38_openfrontier.py"
REMOTE_DATA="/content/curated_dataset.jsonl.gz"
REMOTE_BUNDLE="/content/outputs/adapter_bundle.tar.gz"
LOCAL_OUT_DIR="${REPO_ROOT}/artifacts/colab_posttrain"

usage() {
  cat <<'EOF'
Usage: run_on_colab.sh <command> [options]

Config-driven controller (reads scripts/colab_posttrain/colab_config.env by default).

Commands:
  prepare             Curate & pack dataset locally on Mac (0 Colab CU) -> .jsonl.gz
  usage               Sign in via OAuth2 (if needed) and check Compute Unit balance
  start               Provision GPU session, mount Drive (if enabled), install Unsloth/TRL + hf_transfer
  smoke               Run a fast 10-step sanity check (64 rows, 2048 seq len)
  train               Run configured post-training (auto-uploads LOCAL_CURATED_DATA if present)
  pull                Download adapter_bundle.tar.gz and extract locally
  status              Show CU balance, active Colab sessions, and remote nvidia-smi
  stop                Terminate Colab session immediately to stop CU billing

Controller flags:
  --config FILE       Path to alternative .env config file
  --session NAME      Override COLAB_SESSION
  --gpu TYPE          Override COLAB_GPU (L4 | A100 | H100)
  --data FILE         Override LOCAL_CURATED_DATA to upload to Colab
  --no-drive          Skip Google Drive mount / checkpoint persistence
  --no-high-mem       Do not request high-RAM shape
  --auto-stop         Pull bundle and stop VM after smoke/train
  --no-auto-stop      Keep VM running after smoke/train (useful between smoke and train)

Any unrecognized flags during 'smoke' or 'train' are forwarded directly to train_qwen38_openfrontier.py.

Recommended flow:
  ./scripts/colab_posttrain/run_on_colab.sh prepare
  ./scripts/colab_posttrain/run_on_colab.sh usage
  ./scripts/colab_posttrain/run_on_colab.sh start
  ./scripts/colab_posttrain/run_on_colab.sh smoke --no-auto-stop
  ./scripts/colab_posttrain/run_on_colab.sh train --auto-stop
EOF
}

require_colab() {
  if ! command -v colab >/dev/null 2>&1; then
    echo "Error: 'colab' CLI not found. Install with: uv tool install google-colab-cli" >&2
    exit 1
  fi
}

resolve_local_path() {
  local p="$1"
  if [[ -z "${p}" ]]; then
    echo ""
  elif [[ "${p}" == /* ]]; then
    echo "${p}"
  else
    echo "${REPO_ROOT}/${p}"
  fi
}

remote_output_dir() {
  local run_tag="$1"
  if [[ "${MOUNT_DRIVE}" == "1" ]]; then
    echo "${DRIVE_WORK_DIR}/runs/${COLAB_SESSION}_${run_tag}"
  else
    echo "/content/outputs/${COLAB_SESSION}_${run_tag}"
  fi
}

run_local_prepare() {
  local out_path
  out_path="$(resolve_local_path "${LOCAL_CURATED_DATA}")"
  local -a prep_args=(
    --stage "${STAGE}"
    --dataset-id "${DATASET_ID}"
    --output "${out_path}"
    --max-samples "${PREP_MAX_SAMPLES}"
    --min-chars "${PREP_MIN_CHARS}"
    --max-chars "${PREP_MAX_CHARS}"
    --seed "${PREP_SEED}"
  )
  if [[ -n "${KENTC_TRACES_GLOB}" ]]; then
    prep_args+=(--kentc-traces "${KENTC_TRACES_GLOB}")
  fi

  echo "[local] curating dataset (0 Colab CU) -> ${out_path}"
  if command -v uv >/dev/null 2>&1; then
    (cd "${REPO_ROOT}" && uv run --with datasets python "${PREP_SCRIPT}" "${prep_args[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
  else
    (cd "${REPO_ROOT}" && python3 "${PREP_SCRIPT}" "${prep_args[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
  fi
}

run_remote_install() {
  echo "[colab] installing Unsloth, TRL, PEFT, BitsAndBytes, hf_transfer on '${COLAB_SESSION}'..."
  colab exec -s "${COLAB_SESSION}" --timeout 0 <<'PY'
import os, subprocess, sys

os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
cmds = [
    [sys.executable, "-m", "pip", "install", "-q", "--upgrade", "pip"],
    [
        sys.executable, "-m", "pip", "install", "-q", "--no-deps",
        "bitsandbytes", "accelerate", "xformers", "peft", "trl", "triton", "cut_cross_entropy",
    ],
    [
        sys.executable, "-m", "pip", "install", "-q",
        "unsloth", "datasets", "huggingface_hub", "hf_transfer", "sentencepiece", "protobuf",
    ],
]
for cmd in cmds:
    print("+", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
    if proc.wait() != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)

import torch
print(
    f"[ready] torch={torch.__version__} cuda={torch.cuda.is_available()} "
    f"gpu={torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'none'}",
    flush=True,
)
PY
}

upload_script_and_data() {
  echo "[colab] uploading ${TRAIN_SCRIPT} -> ${REMOTE_SCRIPT}"
  colab upload -s "${COLAB_SESSION}" "${TRAIN_SCRIPT}" "${REMOTE_SCRIPT}"

  UPLOADED_DATA=""
  local local_data_abs
  local_data_abs="$(resolve_local_path "${LOCAL_CURATED_DATA}")"
  if [[ -n "${local_data_abs}" && -f "${local_data_abs}" ]]; then
    echo "[colab] uploading curated local dataset ${local_data_abs} -> ${REMOTE_DATA}"
    colab upload -s "${COLAB_SESSION}" "${local_data_abs}" "${REMOTE_DATA}"
    UPLOADED_DATA="${REMOTE_DATA}"
  else
    echo "[colab] no local curated file at '${local_data_abs}'; Colab will load ${DATASET_ID} directly from HF Hub"
  fi
}

run_remote_training() {
  local -a train_args=("$@")
  upload_script_and_data
  if [[ -n "${UPLOADED_DATA}" ]]; then
    train_args+=(--train-file "${UPLOADED_DATA}")
  fi

  local args_json
  args_json="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${train_args[@]}")"
  local hf_token_json
  hf_token_json="$(python3 -c 'import json, os; print(json.dumps(os.environ.get("HF_TOKEN", "")))')"

  echo "[colab] executing training on session '${COLAB_SESSION}' with args: ${args_json}"
  colab exec -s "${COLAB_SESSION}" --timeout 0 <<PY
import os, subprocess, sys

env = os.environ.copy()
env["HF_XET_HIGH_PERFORMANCE"] = "1"
hf_token = ${hf_token_json}
if hf_token:
    env["HF_TOKEN"] = hf_token

cmd = [sys.executable, "${REMOTE_SCRIPT}", *${args_json}]
print("+", " ".join(cmd), flush=True)
proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
assert proc.stdout is not None
for line in proc.stdout:
    print(line, end="", flush=True)
rc = proc.wait()
if rc != 0:
    raise subprocess.CalledProcessError(rc, cmd)
PY
}

pull_bundle() {
  local ts
  ts="$(date +%Y%m%d-%H%M%S)"
  local dest_dir="${LOCAL_OUT_DIR}/${COLAB_SESSION}-${ts}"
  mkdir -p "${dest_dir}"
  local local_archive="${dest_dir}/adapter_bundle.tar.gz"

  echo "[colab] downloading ${REMOTE_BUNDLE} -> ${local_archive}"
  colab download -s "${COLAB_SESSION}" "${REMOTE_BUNDLE}" "${local_archive}"
  tar -xzf "${local_archive}" -C "${dest_dir}"
  echo "[local] extracted adapter to ${dest_dir}/final_adapter"
  ls -lh "${dest_dir}/final_adapter"
}

stop_session() {
  echo "[colab] stopping session '${COLAB_SESSION}' to halt Compute Unit usage..."
  colab stop -s "${COLAB_SESSION}"
}

if [[ $# -lt 1 ]]; then
  usage
  exit 1
fi

case "$1" in
  -h|--help|help)
    usage
    exit 0
    ;;
esac

CMD="$1"
shift

EXTRA_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --config)
      CONFIG_FILE="$2"
      # shellcheck disable=SC1090
      source "${CONFIG_FILE}"
      shift 2
      ;;
    --session)
      COLAB_SESSION="$2"
      shift 2
      ;;
    --gpu)
      COLAB_GPU="$2"
      shift 2
      ;;
    --data)
      LOCAL_CURATED_DATA="$2"
      shift 2
      ;;
    --no-drive)
      MOUNT_DRIVE="0"
      shift
      ;;
    --no-high-mem)
      COLAB_HIGH_MEM="0"
      shift
      ;;
    --auto-stop)
      AUTO_STOP="1"
      shift
      ;;
    --no-auto-stop)
      AUTO_STOP="0"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

case "${CMD}" in
  prepare)
    run_local_prepare
    exit 0
    ;;
esac

require_colab

case "${CMD}" in
  usage|login)
    colab usage
    ;;
  start)
    NEW_FLAGS=(-s "${COLAB_SESSION}" --gpu "${COLAB_GPU}")
    if [[ "${COLAB_HIGH_MEM}" == "1" ]]; then
      NEW_FLAGS+=(--high-mem)
    fi
    echo "[colab] provisioning session '${COLAB_SESSION}' (gpu=${COLAB_GPU}, high_mem=${COLAB_HIGH_MEM})..."
    colab new "${NEW_FLAGS[@]}"
    if [[ "${MOUNT_DRIVE}" == "1" ]]; then
      echo "[colab] mounting Google Drive at /content/drive for persistent checkpoints..."
      colab drivemount -s "${COLAB_SESSION}" /content/drive
    fi
    run_remote_install
    ;;
  smoke)
    OUT_DIR="$(remote_output_dir "smoke")"
    run_remote_training \
      --stage "${STAGE}" \
      --model-id "${MODEL_ID}" \
      --dataset-id "${DATASET_ID}" \
      --output-dir "${OUT_DIR}" \
      --max-samples 64 \
      --max-steps 10 \
      --max-seq-length 2048 \
      --batch-size 1 \
      --grad-accum 4 \
      --lora-r "${LORA_R}" \
      --lora-alpha "${LORA_ALPHA}" \
      --logging-steps 1 \
      --save-steps 10 \
      --bundle-path "${REMOTE_BUNDLE}" \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    if [[ "${AUTO_STOP}" == "1" ]]; then
      pull_bundle
      stop_session
    fi
    ;;
  train)
    OUT_DIR="$(remote_output_dir "${STAGE}")"
    TRAIN_FLAGS=(
      --stage "${STAGE}"
      --model-id "${MODEL_ID}"
      --dataset-id "${DATASET_ID}"
      --output-dir "${OUT_DIR}"
      --max-seq-length "${MAX_SEQ_LENGTH}"
      --max-steps "${MAX_STEPS}"
      --num-epochs "${NUM_EPOCHS}"
      --batch-size "${BATCH_SIZE}"
      --grad-accum "${GRAD_ACCUM}"
      --lora-r "${LORA_R}"
      --lora-alpha "${LORA_ALPHA}"
      --save-steps "${SAVE_STEPS}"
      --logging-steps "${LOGGING_STEPS}"
      --bundle-path "${REMOTE_BUNDLE}"
    )
    if [[ -n "${ADAPTER_PATH}" ]]; then
      TRAIN_FLAGS+=(--adapter-path "${ADAPTER_PATH}")
    fi
    if [[ -n "${RESUME_FROM_CHECKPOINT}" ]]; then
      TRAIN_FLAGS+=(--resume-from-checkpoint "${RESUME_FROM_CHECKPOINT}")
    fi
    if [[ -n "${LEARNING_RATE}" ]]; then
      TRAIN_FLAGS+=(--lr "${LEARNING_RATE}")
    fi
    if [[ "${RESPONSES_ONLY}" == "1" ]]; then
      TRAIN_FLAGS+=(--responses-only)
    else
      TRAIN_FLAGS+=(--no-responses-only)
    fi
    if [[ -n "${HF_PUSH_REPO}" ]]; then
      TRAIN_FLAGS+=(--hf-push-repo "${HF_PUSH_REPO}")
    fi
    if [[ -n "${EXPORT_GGUF}" ]]; then
      TRAIN_FLAGS+=(--export-gguf "${EXPORT_GGUF}")
    fi
    run_remote_training "${TRAIN_FLAGS[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    if [[ "${AUTO_STOP}" == "1" ]]; then
      pull_bundle
      stop_session
    fi
    ;;
  pull)
    pull_bundle
    ;;
  status)
    colab usage
    colab sessions
    colab exec -s "${COLAB_SESSION}" --timeout 30 <<'PY'
import subprocess
subprocess.run(["nvidia-smi"], check=False)
PY
    ;;
  stop)
    stop_session
    ;;
  *)
    echo "Unknown command: ${CMD}" >&2
    usage
    exit 1
    ;;
esac
