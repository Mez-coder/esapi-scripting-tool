// esapi-usage: resolve which ESAPI symbols a script actually uses, precisely.
//
// Parses the script's .cs files, binds them against a version's reference
// assemblies (the 16.1 DLLs the script was written for -- we do NOT need the
// target version's DLLs), and uses the Roslyn semantic model to resolve every
// member access / call / type reference to its documentation-comment id
// (e.g. "P:VMS.TPS.Common.Model.API.PlanSetup.Dose"). That id is exactly what
// the compatibility catalogue is keyed on, so the downstream join is an exact
// id-to-id match with no name-collision false positives.
//
// It only needs the assemblies you have. Missing dependencies are tolerated:
// Roslyn binds what it can and treats the rest as unknown, which is enough to
// resolve the ESAPI calls. XAML-generated members (InitializeComponent, x:Name
// fields) show up as local errors but do not disturb resolution of the ESAPI
// calls around them, so no markup compile is required.
//
// Usage:
//   dotnet run --project compat/UsageExtractor -- \
//       --refs "...\references\v16.1_dll" \
//       --out compat/Example_DVH.usage.json \
//       "...\test_scripts\Example_DVH.cs" "...\test_scripts\MainControl.xaml.cs"
//
// Optional: --lib <dir> (repeatable) and --framework-dir <dir> to help resolve
// framework/WPF types (auto-detects .NET Framework 4.x reference assemblies).

using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace EsapiUsageExtractor;

internal static class Program
{
    // We only care about symbols defined in the ESAPI assemblies.
    private const string EsapiAssemblyPrefix = "VMS.TPS";

    private static int Main(string[] args)
    {
        string? refsDir = null;
        string? outPath = null;
        var scripts = new List<string>();
        var libDirs = new List<string>();
        string? frameworkDir = null;

        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--refs": refsDir = Next(args, ref i); break;
                case "--out": outPath = Next(args, ref i); break;
                case "--lib": libDirs.Add(Next(args, ref i)); break;
                case "--framework-dir": frameworkDir = Next(args, ref i); break;
                default:
                    if (args[i].StartsWith("--")) { Console.Error.WriteLine($"Unknown option: {args[i]}"); return 2; }
                    scripts.Add(args[i]);
                    break;
            }
        }

        if (refsDir is null || outPath is null || scripts.Count == 0)
        {
            Console.Error.WriteLine("Usage: esapi-usage --refs <dir> --out <file.json> <script.cs> [<script.cs> ...] " +
                                    "[--lib <dir>]... [--framework-dir <dir>]");
            return 2;
        }
        foreach (var s in scripts)
            if (!File.Exists(s)) { Console.Error.WriteLine($"Script file not found: {s}"); return 2; }

        // --- references -------------------------------------------------
        var refPaths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        AddDllsFromDir(refsDir, refPaths);
        foreach (var d in libDirs) AddDllsFromDir(d, refPaths);
        frameworkDir ??= DefaultFrameworkDir();
        if (frameworkDir is not null && Directory.Exists(frameworkDir))
            AddDllsFromDir(frameworkDir, refPaths);

        var references = new List<MetadataReference>();
        foreach (var p in refPaths)
        {
            try { references.Add(MetadataReference.CreateFromFile(p)); }
            catch { /* not a managed assembly: skip */ }
        }

        // --- parse the script sources -----------------------------------
        var trees = new List<SyntaxTree>();
        foreach (var s in scripts)
        {
            var text = File.ReadAllText(s);
            trees.Add(CSharpSyntaxTree.ParseText(
                text,
                new CSharpParseOptions(LanguageVersion.Latest),
                path: Path.GetFullPath(s)));
        }

        var compilation = CSharpCompilation.Create(
            "scriptusage",
            syntaxTrees: trees,
            references: references,
            options: new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));

        // --- resolve ESAPI symbol usage ---------------------------------
        // id -> record (with the set of source locations where it is used).
        var used = new Dictionary<string, UsedSymbol>();

        foreach (var tree in trees)
        {
            var model = compilation.GetSemanticModel(tree);
            foreach (var node in tree.GetRoot().DescendantNodes())
            {
                // Only the node kinds that reference a symbol we'd map to the catalogue.
                if (node is not (InvocationExpressionSyntax or ObjectCreationExpressionSyntax
                    or MemberAccessExpressionSyntax or IdentifierNameSyntax or GenericNameSyntax))
                    continue;

                var info = model.GetSymbolInfo(node);
                var symbol = info.Symbol ?? info.CandidateSymbols.FirstOrDefault();
                if (symbol is null) continue;

                // Canonical definition so the id matches the catalogue (which keys
                // on definitions, not constructed generics / reduced extensions).
                symbol = symbol.OriginalDefinition ?? symbol;

                var asmName = symbol.ContainingAssembly?.Name ?? "";
                if (!asmName.StartsWith(EsapiAssemblyPrefix, StringComparison.Ordinal))
                    continue;

                var id = symbol.GetDocumentationCommentId();
                if (string.IsNullOrEmpty(id) || id.StartsWith("!")) continue;

                if (!used.TryGetValue(id, out var rec))
                {
                    rec = new UsedSymbol
                    {
                        id = id,
                        kind = KindOf(symbol),
                        name = symbol.Name,
                        declaringType = symbol.ContainingType?.ToDisplayString(
                            SymbolDisplayFormat.FullyQualifiedFormat
                                .WithGlobalNamespaceStyle(SymbolDisplayGlobalNamespaceStyle.Omitted)),
                    };
                    used[id] = rec;
                }

                var span = node.GetLocation().GetLineSpan();
                var loc = new Loc
                {
                    file = Path.GetFileName(span.Path),
                    line = span.StartLinePosition.Line + 1,
                    col = span.StartLinePosition.Character + 1,
                };
                // De-dup identical locations (sub-nodes resolve to the same symbol).
                if (!rec.locations.Any(l => l.file == loc.file && l.line == loc.line && l.col == loc.col))
                    rec.locations.Add(loc);
            }
        }

        // Informational: how many bind errors (XAML-generated symbols will appear here).
        int errorCount = compilation.GetDiagnostics()
            .Count(d => d.Severity == DiagnosticSeverity.Error);

        var doc = new UsageDocument
        {
            scripts = scripts.Select(Path.GetFileName).ToList()!,
            referenceDir = Path.GetFullPath(refsDir),
            bindErrorCount = errorCount,
            note = "bindErrorCount includes expected errors from XAML-generated members; " +
                   "it does not affect ESAPI symbol resolution.",
            symbols = used.Values.OrderBy(u => u.id, StringComparer.Ordinal).ToList(),
        };

        File.WriteAllText(outPath, JsonSerializer.Serialize(doc, new JsonSerializerOptions
        {
            WriteIndented = true,
            DefaultIgnoreCondition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull,
        }));
        Console.Error.WriteLine($"Resolved {used.Count} distinct ESAPI symbol(s) used; bind errors: {errorCount} " +
                                $"(XAML-related errors are expected). Wrote {outPath}");
        return 0;
    }

    private static string Next(string[] args, ref int i)
    {
        if (i + 1 >= args.Length) throw new ArgumentException($"Missing value after {args[i]}");
        return args[++i];
    }

    private static void AddDllsFromDir(string dir, HashSet<string> into)
    {
        try { foreach (var f in Directory.EnumerateFiles(dir, "*.dll")) into.Add(Path.GetFullPath(f)); }
        catch { /* ignore unreadable dir */ }
    }

    private static string? DefaultFrameworkDir()
    {
        string[] candidates =
        {
            @"C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.8",
            @"C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.7.2",
            @"C:\Windows\Microsoft.NET\Framework64\v4.0.30319",
        };
        return candidates.FirstOrDefault(Directory.Exists);
    }

    private static string KindOf(ISymbol symbol) => symbol switch
    {
        INamedTypeSymbol t => t.TypeKind switch
        {
            TypeKind.Class => "class",
            TypeKind.Struct => "struct",
            TypeKind.Interface => "interface",
            TypeKind.Enum => "enum",
            TypeKind.Delegate => "delegate",
            _ => t.TypeKind.ToString().ToLowerInvariant(),
        },
        IMethodSymbol m => m.MethodKind switch
        {
            MethodKind.Constructor or MethodKind.StaticConstructor => "constructor",
            MethodKind.UserDefinedOperator or MethodKind.Conversion => "operator",
            _ => "method",
        },
        IPropertySymbol => "property",
        IFieldSymbol => "field",
        IEventSymbol => "event",
        _ => symbol.Kind.ToString().ToLowerInvariant(),
    };
}

internal sealed class UsageDocument
{
    public List<string> scripts { get; set; } = new();
    public string referenceDir { get; set; } = "";
    public int bindErrorCount { get; set; }
    public string? note { get; set; }
    public List<UsedSymbol> symbols { get; set; } = new();
}

internal sealed class UsedSymbol
{
    public string id { get; set; } = "";
    public string kind { get; set; } = "";
    public string name { get; set; } = "";
    public string? declaringType { get; set; }
    public List<Loc> locations { get; set; } = new();
}

internal sealed class Loc
{
    public string file { get; set; } = "";
    public int line { get; set; }
    public int col { get; set; }
}
