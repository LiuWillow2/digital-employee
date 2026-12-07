#!/bin/zsh
# Real-model run of the researcher. Uses ANTHROPIC_API_KEY from the user's login shell (never printed).
cd "$(dirname "$0")/.." || exit 1
source .venv/bin/activate
unset DE_WEB
export DE_LLM_PROVIDER=anthropic DE_DATA_DIR=data_real
[ -z "$ANTHROPIC_API_KEY" ] && [ -f "$HOME/.de_key" ] && source "$HOME/.de_key"   # user-created key file
if [ -z "$ANTHROPIC_API_KEY" ]; then
  echo "NO_KEY: ANTHROPIC_API_KEY is not set in this login shell" | tee data_real_run.log
  exit 2
fi
echo "key present: yes" | tee data_real_run.log
de run researcher "调研 Claude Code、Aider、OpenHands 三款 Coding Agent 在任务规划、工具使用、上下文管理上的技术架构差异" \
  --confirm auto --budget-cost 3 --budget-steps 60 --budget-minutes 40 < /dev/null 2>&1 | tee -a data_real_run.log
echo "RUN_FINISHED" | tee -a data_real_run.log
