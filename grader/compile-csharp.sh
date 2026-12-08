#!/bin/sh
set -eu

for reference in /usr/share/dotnet/packs/Microsoft.NETCore.App.Ref/*/ref/net8.0/*.dll; do
    set -- "$@" "-reference:$reference"
done
sdk=$(find /usr/share/dotnet/sdk -path '*/Roslyn/bincore/csc.dll' -print -quit)
exec dotnet exec "$sdk" -noconfig -nostdlib+ -nologo -langversion:12.0 -target:exe \
    -out:/work/Submission.dll "$@" /work/Program.cs
