#!/bin/zsh
# Answer a waiting real-model task and keep running it. usage: real_continue.sh <task> <answer>
cd "$(dirname "$0")/.." || exit 1
source .venv/bin/activate
unset DE_WEB
export DE_LLM_PROVIDER=anthropic DE_DATA_DIR=data_real
[ -z "$ANTHROPIC_API_KEY" ] && [ -f "$HOME/.de_key" ] && source "$HOME/.de_key"
[ -z "$ANTHROPIC_API_KEY" ] && { echo NO_KEY; exit 2; }
de answer "$1" "$2" --run < /dev/null 2>&1 | tee -a data_real_run.log
echo "RUN_FINISHED" | tee -a data_real_run.log
