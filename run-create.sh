#!/bin/sh

date=$(date '+%Y-%m-%d')
port=5432

if [ "$OS" = "Darwin" ]; then
  server=$(ipconfig getifaddr en0)
else
  server=$(hostname -i | awk '{print $1}')
fi

if [ $# -ne 1 ] && [ $# -ne 2 ]; then
  echo "Usage: $0 [server] [port]"
  echo "$0 localhost 5432"
  exit 1
fi

if [ ! -x "$(command -v psql)" ]; then
  echo "please install psql"
  exit 2
fi

if [ -n "$1" ]; then
  server=$1
fi

if [ -n "$2" ]; then
  port=$2
fi

echo "server is '$server', port is set to '$port'."
echo "Press enter to continue"
read -r x
echo "$x" > /dev/null

echo enter postgres user password to add finance_db objects
psql -X -v ON_ERROR_STOP=1 -h "${server}" -p "${port}" -d postgres -U henninb -f finance_db-create.sql 2>&1 | tee -a "finance_db-create-${date}.log"

echo enter postgres user password to add finance_test_db objects
psql -X -v ON_ERROR_STOP=1 -h "${server}" -p "${port}" -d postgres -U henninb -f finance_test_db-create.sql 2>&1 | tee -a "finance_test_db-create-${date}.log"

echo psql finance_db -U henninb -h "${server}" -p "${port}"
echo psql finance_test_db -U henninb -h "${server}" -p "${port}"

exit 0
