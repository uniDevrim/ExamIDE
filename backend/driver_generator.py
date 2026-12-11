"""
Driver Generator Modülü
Fonksiyon tabanlı sorular için test case sürücüsü (driver/harness) ve
öğrenci başlangıç kodu (starter code) üretir.
"""

import json
from typing import List, Dict, Any, Optional


def _map_cpp_type(t: Optional[str]) -> str:
    """JSON'dan gelen tip string'ini geçerli C++ tipine dönüştürür."""
    if not t:
        return "void"
    t = t.strip()
    mapping = {
        "int": "int",
        "float": "float",
        "double": "double",
        "bool": "bool",
        "boolean": "bool",
        "string": "std::string",
        "str": "std::string",
        "char": "char",
        "long": "long long",
        "void": "void"
    }
    low = t.lower()
    if low in mapping:
        return mapping[low]

    # std::vector desteği (örn: list<int>, vector<int>, int[])
    if low.endswith("[]"):
        return f"std::vector<{_map_cpp_type(t[:-2])}>"
    for prefix in ("vector<", "std::vector<", "list<"):
        if low.startswith(prefix) and low.endswith(">"):
            return f"std::vector<{_map_cpp_type(t[len(prefix):-1])}>"

    return t


def generate_python_driver(student_code: str, function_name: str) -> str:
    """
    Python için test runner driver kodu üretir.
    stdin'den JSON test senaryolarını okur, öğrenci fonksiyonunu çağırır ve
    her testin sonucunu fd 3'e JSON dizisi olarak yazar.
    Öğrencinin print çıktılarını test bazında yakalar.
    """
    return f'''import sys
import json
import io
import os
import traceback

__result_stream = os.fdopen(3, "w", encoding="utf-8", closefd=False)
__nonce = os.environ["EXAMIDE_NONCE"]

def __error(kind, message):
    return {{"status": "error", "error_type": kind, "message": message}}

def __runtime_error(error):
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename == "solution.py"]
    location = f"Satır {{frames[-1].lineno}}: " if frames else ""
    return __error("runtime", f"{{location}}{{type(error).__name__}}: {{error}}")

def __run_driver():
    test_cases = json.load(sys.stdin)
    sys.stdin = sys.__stdin__ = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    namespace = {{"__name__": "student_solution", "__file__": "solution.py"}}
    module_out = sys.stdout = io.StringIO()
    load_error = None
    try:
        compiled = compile({student_code!r}, "solution.py", "exec", dont_inherit=True)
    except SyntaxError as error:
        load_error = __error("compilation", f"Satır {{error.lineno}}: {{error.msg}}")
    else:
        try:
            exec(compiled, namespace)
        except BaseException as error:
            load_error = __runtime_error(error)
    func = namespace.get({function_name!r})
    if load_error is None and not callable(func):
        load_error = __error("runtime", {f"{function_name} fonksiyonu bulunamadı."!r})

    rows = []
    for index, case in enumerate(test_cases):
        row = load_error.copy() if load_error else {{}}
        captured = sys.stdout = io.StringIO()
        if not row:
            args = case.get("input", [])
            try:
                output = func(*(args if isinstance(args, list) else [args]))
                row = {{"status": "success", "output": output}}
            except BaseException as error:
                row = __runtime_error(error)
        diagnostics = (module_out.getvalue() if index == 0 else "") + captured.getvalue()
        try:
            encoded = json.dumps(dict(row, index=index, stdout=diagnostics), allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError):
            row = __error("unserializable_return", "Dönüş değeri JSON biçimine dönüştürülemiyor.")
            encoded = json.dumps(dict(row, index=index, stdout=diagnostics))
        rows.append(encoded)
    __result_stream.write(__nonce + "\\n[" + ",".join(rows) + "]\\n")
    __result_stream.flush()

if __name__ == "__main__":
    __run_driver()
'''


def generate_cpp_driver(student_code: str, function_name: str, parameters: List[Dict[str, Any]], return_type: str) -> str:
    """
    C++ için test runner driver kodu üretir.
    nlohmann/json kütüphanesini kullanarak stdin'den JSON test case'lerini deserialize eder,
    fonksiyonu çağırır ve sonuçları JSON dizisi olarak stdout'a yazar.
    Öğrencinin std::cout çıktılarını yakalar.
    """
    cpp_return_type = _map_cpp_type(return_type)

    # Parametre deserializasyonu ve argüman listesi
    arg_extractions = []
    arg_names = []

    for i, p in enumerate(parameters):
        p_name = p.get("name", f"param_{i}")
        p_type = _map_cpp_type(p.get("type", "int"))
        arg_names.append(p_name)
        extraction = (
            f"            {p_type} {p_name};\n"
            f"            if (input_val.is_array() && {i} < input_val.size()) {{\n"
            f"                {p_name} = input_val[{i}].get<{p_type}>();\n"
            f"            }} else if (!input_val.is_array() && {i} == 0) {{\n"
            f"                {p_name} = input_val.get<{p_type}>();\n"
            f"            }}"
        )
        arg_extractions.append(extraction)

    extractions_str = "\n".join(arg_extractions)
    args_pass_str = ", ".join(arg_names)

    if cpp_return_type == "void":
        call_and_output = (
            f"            {function_name}({args_pass_str});\n"
            f"            std::cout.rdbuf(old_buf);\n"
            f"            results.push_back({{\n"
            f"                {{\"index\", i}},\n"
            f"                {{\"status\", \"success\"}},\n"
            f"                {{\"output\", nullptr}},\n"
            f"                {{\"stdout\", test_ss.str()}}\n"
            f"            }});"
        )
    else:
        call_and_output = (
            f"            auto func_res = {function_name}({args_pass_str});\n"
            f"            std::cout.rdbuf(old_buf);\n"
            f"            results.push_back({{\n"
            f"                {{\"index\", i}},\n"
            f"                {{\"status\", \"success\"}},\n"
            f"                {{\"output\", func_res}},\n"
            f"                {{\"stdout\", test_ss.str()}}\n"
            f"            }});"
        )

    driver_code = f"""#include <iostream>
#include <vector>
#include <string>
#include <sstream>
#include <exception>
#include <cstdio>
#include <cstdlib>
#include <unistd.h>
#include <nlohmann/json.hpp>

using json = nlohmann::json;

// --- Öğrenci Kodu Başlangıcı ---
#line 1 "solution.cpp"
{student_code}
#line 1 "driver.cpp"
// --- Öğrenci Kodu Sonu ---

int main() {{
    std::ios_base::sync_with_stdio(false);
    std::cin.tie(NULL);
    const auto* nonce = std::getenv("EXAMIDE_NONCE");
    auto emit = [nonce](const std::string& result) {{
        dprintf(3, "%s\\n%s\\n", nonce, result.c_str());
    }};

    json test_cases;
    try {{
        std::string raw_input((std::istreambuf_iterator<char>(std::cin)), std::istreambuf_iterator<char>());
        if (raw_input.empty()) {{
            emit("[]");
            return 0;
        }}
        test_cases = json::parse(raw_input);
    }} catch (const std::exception& e) {{
        json err_arr = json::array({{
            {{ {{"index", 0}}, {{"status", "error"}}, {{"error_type", "input_parse"}}, {{"message", e.what()}}, {{"stdout", ""}} }}
        }});
        emit(err_arr.dump());
        return 0;
    }}

    json results = json::array();
    for (size_t i = 0; i < test_cases.size(); ++i) {{
        std::stringstream test_ss;
        auto* old_buf = std::cout.rdbuf(test_ss.rdbuf());
        try {{
            auto& tc = test_cases[i];
            auto input_val = tc.value("input", json::array());
{extractions_str}
{call_and_output}
        }} catch (const std::exception& e) {{
            std::cout.rdbuf(old_buf);
            results.push_back({{
                {{"index", i}},
                {{"status", "error"}},
                {{"error_type", "runtime"}},
                {{"message", e.what()}},
                {{"stdout", test_ss.str()}}
            }});
        }} catch (...) {{
            std::cout.rdbuf(old_buf);
            results.push_back({{
                {{"index", i}},
                {{"status", "error"}},
                {{"error_type", "runtime"}},
                {{"message", "Bilinmeyen çalışma zamanı hatası"}},
                {{"stdout", test_ss.str()}}
            }});
        }}
        std::cout.rdbuf(old_buf);
    }}

    emit(results.dump());
    return 0;
}}
"""
    return driver_code


def generate_csharp_driver(student_code: str, function_name: str, parameters: List[Dict[str, Any]], return_type: str) -> str:
    """
    C# (.NET 7) için test runner driver kodu üretir.
    System.Text.Json ile stdin'i okur, Solution sınıfı ve reflection üzerinden metodu çağırır.
    Öğrencinin Console.WriteLine çıktılarını yakalar.
    """
    driver_code = f"""using System;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text;
using Microsoft.Win32.SafeHandles;

// --- Öğrenci Kodu Başlangıcı ---
#line 1 "solution.cs"
{student_code}
#line default
// --- Öğrenci Kodu Sonu ---

public class DriverProgram
{{
    public static void Main(string[] args)
    {{
        var realOut = Console.Out;
        using var result = new StreamWriter(
            new FileStream(new SafeFileHandle((IntPtr)3, ownsHandle: false), FileAccess.Write),
            new UTF8Encoding(false));
        var nonce = Environment.GetEnvironmentVariable("EXAMIDE_NONCE");
        void Emit(string payload)
        {{
            result.WriteLine(nonce);
            result.WriteLine(payload);
            result.Flush();
        }}
        string input = Console.In.ReadToEnd();
        if (string.IsNullOrWhiteSpace(input))
        {{
            Emit("[]");
            return;
        }}

        var results = new List<Dictionary<string, object>>();
        try
        {{
            var doc = JsonNode.Parse(input)?.AsArray();
            if (doc == null)
            {{
                Emit("[]");
                return;
            }}

            var method = typeof(Solution).GetMethod("{function_name}");
            if (method == null)
            {{
                for (int i = 0; i < doc.Count; i++)
                {{
                    results.Add(new Dictionary<string, object>
                    {{
                        {{ "index", i }},
                        {{ "status", "error" }},
                        {{ "error_type", "runtime" }},
                        {{ "message", "'{function_name}' metodu Solution sınıfında bulunamadı." }},
                        {{ "stdout", "" }}
                    }});
                }}
                Emit(JsonSerializer.Serialize(results));
                return;
            }}

            object instance = method.IsStatic ? null : Activator.CreateInstance(typeof(Solution));

            for (int i = 0; i < doc.Count; i++)
            {{
                using (var sw = new StringWriter())
                {{
                    Console.SetOut(sw);
                    try
                    {{
                        var tc = doc[i];
                        var inputNode = tc?["input"];
                        var paramInfos = method.GetParameters();
                        object[] paramValues = new object[paramInfos.Length];

                        for (int p = 0; p < paramInfos.Length; p++)
                        {{
                            JsonNode valNode = inputNode is JsonArray arr && p < arr.Count ? arr[p] : (p == 0 ? inputNode : null);
                            if (valNode == null)
                            {{
                                paramValues[p] = paramInfos[p].DefaultValue;
                            }}
                            else
                            {{
                                paramValues[p] = JsonSerializer.Deserialize(valNode.ToJsonString(), paramInfos[p].ParameterType);
                            }}
                        }}

                        var retVal = method.Invoke(instance, paramValues);
                        Console.SetOut(realOut);
                        results.Add(new Dictionary<string, object>
                        {{
                            {{ "index", i }},
                            {{ "status", "success" }},
                            {{ "output", retVal }},
                            {{ "stdout", sw.ToString() }}
                        }});
                    }}
                    catch (Exception ex)
                    {{
                        Console.SetOut(realOut);
                        string msg = ex.InnerException != null ? ex.InnerException.Message : ex.Message;
                        results.Add(new Dictionary<string, object>
                        {{
                            {{ "index", i }},
                            {{ "status", "error" }},
                            {{ "error_type", "runtime" }},
                            {{ "message", msg }},
                            {{ "stdout", sw.ToString() }}
                        }});
                    }}
                    finally
                    {{
                        Console.SetOut(realOut);
                    }}
                }}
            }}
        }}
        catch (Exception ex)
        {{
            results.Add(new Dictionary<string, object>
            {{
                {{ "index", 0 }},
                {{ "status", "error" }},
                {{ "error_type", "runtime" }},
                {{ "message", ex.Message }},
                {{ "stdout", "" }}
            }});
        }}
        finally
        {{
            Console.SetOut(realOut);
        }}

        Emit(JsonSerializer.Serialize(results));
    }}
}}
"""
    return driver_code


def generate_starter_code(lang: str, function_name: str, parameters: List[Dict[str, Any]], return_type: str) -> str:
    """
    Öğrenciye IDE'de gösterilecek boş fonksiyon başlangıç kodunu (starter code) üretir.
    """
    lang = (lang or "").lower().strip()
    if lang in ("python", "py"):
        params_str = ", ".join([p.get("name", f"param{i}") for i, p in enumerate(parameters)])
        return f'def {function_name}({params_str}):\n    raise NotImplementedError("Not implemented")\n'

    elif lang in ("cpp", "c++", "c"):
        cpp_ret = _map_cpp_type(return_type) if return_type else "void"
        cpp_params = []
        for i, p in enumerate(parameters):
            p_type = _map_cpp_type(p.get("type", "int"))
            p_name = p.get("name", f"param{i}")
            cpp_params.append(f"{p_type} {p_name}")
        params_str = ", ".join(cpp_params)
        return (
            f"#include <iostream>\n"
            f"#include <vector>\n"
            f"#include <string>\n"
            f"#include <stdexcept>\n\n"
            f"{cpp_ret} {function_name}({params_str}) {{\n"
            f'    throw std::logic_error("Not implemented");\n'
            f"}}\n"
        )

    elif lang in ("csharp", "c#", "cs"):
        cs_ret = _map_csharp_type(return_type or "void")
        cs_params = []
        for i, p in enumerate(parameters):
            p_type = _map_csharp_type(p.get("type", "int"))
            p_name = p.get("name", f"param{i}")
            cs_params.append(f"{p_type} {p_name}")
        params_str = ", ".join(cs_params)
        return (
            f"using System;\n"
            f"using System.Collections.Generic;\n\n"
            f"public class Solution\n"
            f"{{\n"
            f"    public static {cs_ret} {function_name}({params_str})\n"
            f"    {{\n"
            f"        throw new NotImplementedException();\n"
            f"    }}\n"
            f"}}\n"
        )

    return ""


def _map_csharp_type(name: str) -> str:
    name = name.strip()
    lowered = name.lower()
    if lowered.endswith("[]"):
        return _map_csharp_type(name[:-2]) + "[]"
    for prefix in ("list<", "vector<", "std::vector<"):
        if lowered.startswith(prefix) and lowered.endswith(">"):
            return f"List<{_map_csharp_type(name[len(prefix):-1])}>"
    return {"boolean": "bool", "str": "string"}.get(lowered, name)
