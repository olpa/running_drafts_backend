#!/bin/sh

set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
# shellcheck source=deployment/common.sh
. "$script_dir/common.sh"
select_target "${1:?usage: $0 dev|prod [compose-up-options...]}"
shift

# Set TERMS_DATE in the selected target env file to the date shown by its editor.
compose up --detach --no-build --force-recreate "$@" api
