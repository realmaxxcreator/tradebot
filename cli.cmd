@echo off
rem Shortcut: .\cli <command>  =  docker compose run --rm cli <command>
docker compose run --rm cli %*
