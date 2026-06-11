// esapi-surface: dump the public/protected API surface of one or more .NET
// assemblies to JSON, keyed by the XML documentation-comment id.
//
// It does NOT execute any code in the target assemblies. It loads them as
// Roslyn metadata references and walks the symbol tree. The documentation-
// comment id (e.g. "M:VMS.TPS.Common.Model.API.PlanSetup.AddBeam(...)") is the
// same identifier 2_parse.py stores as `id` (minus the two-letter prefix), so
// the downstream diff joins straight to the embedded docs.
//
// Usage:
//   dotnet run --project compat/SurfaceExtractor -- \
//       --version 16.1 \
//       --out compat/surface_16.1.json \
//       "C:\path\VMS.TPS.Common.Model.API.dll" \
//       "C:\path\VMS.TPS.Common.Model.Types.dll"
//
// Optional resolution help (so member types resolve to clean names):
//   --lib "C:\path\to\folder\of\dependency\dlls"     (repeatable)
//   --framework-dir "C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.8"
//
// By default the tool also references every *.dll sitting in the same folder as
// each target assembly (ESAPI dependencies live together), which resolves most
// VMS types automatically.

using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;

namespace EsapiSurfaceExtractor;

internal static class Program
{
    private static int Main(string[] args)
    {
        string? version = null;
        string? outPath = null;
        var targets = new List<string>();
        var libDirs = new List<string>();
        string? frameworkDir = null;

        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--version": version = Next(args, ref i); break;
                case "--out": outPath = Next(args, ref i); break;
                case "--lib": libDirs.Add(Next(args, ref i)); break;
                case "--framework-dir": frameworkDir = Next(args, ref i); break;
                default:
                    if (args[i].StartsWith("--"))
                    {
                        Console.Error.WriteLine($"Unknown option: {args[i]}");
                        return 2;
                    }
                    targets.Add(args[i]);
                    break;
            }
        }

        if (version is null || outPath is null || targets.Count == 0)
        {
            Console.Error.WriteLine(
                "Usage: esapi-surface --version <v> --out <file.json> <dll> [<dll> ...] " +
                "[--lib <dir>]... [--framework-dir <dir>]");
            return 2;
        }

        foreach (var t in targets)
        {
            if (!File.Exists(t))
            {
                Console.Error.WriteLine($"Target assembly not found: {t}");
                return 2;
            }
        }

        // ------------------------------------------------------------------
        // Assemble references. Targets are the assemblies we emit. We also add
        // sibling DLLs, any --lib directories, and the framework reference
        // assemblies so member signatures resolve to real named types rather
        // than error types (which would corrupt the doc-comment ids).
        // ------------------------------------------------------------------
        var targetRefs = targets
            .Select(p => MetadataReference.CreateFromFile(Path.GetFullPath(p)))
            .ToList();

        var referencePaths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        // Sibling DLLs of each target.
        foreach (var t in targets)
        {
            var dir = Path.GetDirectoryName(Path.GetFullPath(t));
            if (dir is not null)
                AddDllsFromDir(dir, referencePaths);
        }
        foreach (var d in libDirs) AddDllsFromDir(d, referencePaths);

        // Framework reference assemblies. Auto-detect the common .NET Framework
        // 4.8 location on Windows if not supplied.
        frameworkDir ??= DefaultFrameworkDir();
        if (frameworkDir is not null && Directory.Exists(frameworkDir))
            AddDllsFromDir(frameworkDir, referencePaths);

        // Don't double-add the targets themselves as plain references.
        foreach (var t in targets) referencePaths.Remove(Path.GetFullPath(t));

        var extraRefs = new List<MetadataReference>();
        foreach (var p in referencePaths)
        {
            try { extraRefs.Add(MetadataReference.CreateFromFile(p)); }
            catch { /* skip anything that isn't a readable managed assembly */ }
        }

        var compilation = CSharpCompilation.Create(
            "surface",
            references: targetRefs.Concat(extraRefs),
            options: new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));

        // ------------------------------------------------------------------
        // Walk each target assembly's global namespace.
        // ------------------------------------------------------------------
        var records = new List<SymbolRecord>();
        for (int i = 0; i < targets.Count; i++)
        {
            if (compilation.GetAssemblyOrModuleSymbol(targetRefs[i]) is IAssemblySymbol asm)
                WalkNamespace(asm.GlobalNamespace, records);
            else
                Console.Error.WriteLine($"Warning: could not load assembly symbol for {targets[i]}");
        }

        records.Sort((a, b) => string.CompareOrdinal(a.id, b.id));

        var doc = new SurfaceDocument
        {
            version = version,
            assemblies = targets.Select(Path.GetFileName).ToList()!,
            symbolCount = records.Count,
            symbols = records,
        };

        var json = JsonSerializer.Serialize(doc, new JsonSerializerOptions
        {
            WriteIndented = true,
            DefaultIgnoreCondition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull,
        });
        File.WriteAllText(outPath, json);
        Console.Error.WriteLine($"Wrote {records.Count} symbols for v{version} -> {outPath}");
        return 0;
    }

    private static string Next(string[] args, ref int i)
    {
        if (i + 1 >= args.Length) throw new ArgumentException($"Missing value after {args[i]}");
        return args[++i];
    }

    private static void AddDllsFromDir(string dir, HashSet<string> into)
    {
        try
        {
            foreach (var f in Directory.EnumerateFiles(dir, "*.dll"))
                into.Add(Path.GetFullPath(f));
        }
        catch { /* unreadable dir: ignore */ }
    }

    private static string? DefaultFrameworkDir()
    {
        // Common .NET Framework 4.x reference-assembly locations on Windows.
        string[] candidates =
        {
            @"C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.8",
            @"C:\Program Files (x86)\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.7.2",
            @"C:\Windows\Microsoft.NET\Framework64\v4.0.30319",
        };
        return candidates.FirstOrDefault(Directory.Exists);
    }

    // -----------------------------------------------------------------------
    // Symbol tree walk.
    // -----------------------------------------------------------------------
    private static void WalkNamespace(INamespaceSymbol ns, List<SymbolRecord> sink)
    {
        foreach (var type in ns.GetTypeMembers())
            WalkType(type, sink);
        foreach (var child in ns.GetNamespaceMembers())
            WalkNamespace(child, sink);
    }

    private static void WalkType(INamedTypeSymbol type, List<SymbolRecord> sink)
    {
        if (!IsConsumerVisible(type)) return;

        Emit(type, sink);

        foreach (var member in type.GetMembers())
        {
            if (member is INamedTypeSymbol nested)
            {
                WalkType(nested, sink);
                continue;
            }
            if (!IsConsumerVisible(member)) continue;
            if (member.IsImplicitlyDeclared) continue;

            // Skip the accessor methods that back properties/events; the
            // property/event itself is emitted.
            if (member is IMethodSymbol m && m.MethodKind is
                    MethodKind.PropertyGet or MethodKind.PropertySet or
                    MethodKind.EventAdd or MethodKind.EventRemove or MethodKind.EventRaise)
                continue;

            Emit(member, sink);
        }
    }

    private static bool IsConsumerVisible(ISymbol s) =>
        s.DeclaredAccessibility is Accessibility.Public
            or Accessibility.Protected
            or Accessibility.ProtectedOrInternal;

    // -----------------------------------------------------------------------
    // Emit one symbol record.
    // -----------------------------------------------------------------------
    private static readonly SymbolDisplayFormat FqType = SymbolDisplayFormat.FullyQualifiedFormat
        .WithGlobalNamespaceStyle(SymbolDisplayGlobalNamespaceStyle.Omitted);

    private static readonly SymbolDisplayFormat SigFormat = new(
        globalNamespaceStyle: SymbolDisplayGlobalNamespaceStyle.Omitted,
        typeQualificationStyle: SymbolDisplayTypeQualificationStyle.NameAndContainingTypes,
        genericsOptions: SymbolDisplayGenericsOptions.IncludeTypeParameters,
        memberOptions: SymbolDisplayMemberOptions.IncludeType
                       | SymbolDisplayMemberOptions.IncludeParameters
                       | SymbolDisplayMemberOptions.IncludeModifiers
                       | SymbolDisplayMemberOptions.IncludeAccessibility
                       | SymbolDisplayMemberOptions.IncludeConstantValue,
        parameterOptions: SymbolDisplayParameterOptions.IncludeType
                          | SymbolDisplayParameterOptions.IncludeName
                          | SymbolDisplayParameterOptions.IncludeParamsRefOut
                          | SymbolDisplayParameterOptions.IncludeDefaultValue,
        miscellaneousOptions: SymbolDisplayMiscellaneousOptions.UseSpecialTypes);

    private static void Emit(ISymbol symbol, List<SymbolRecord> sink)
    {
        var id = symbol.GetDocumentationCommentId();
        if (string.IsNullOrEmpty(id)) return;          // compiler-only symbols
        if (id.StartsWith("!")) return;                // unresolved/error symbol

        var (isObsolete, obsoleteMessage) = ReadObsolete(symbol);

        var rec = new SymbolRecord
        {
            id = id,
            kind = KindOf(symbol),
            name = NameOf(symbol),
            declaringType = symbol.ContainingType?.ToDisplayString(FqType),
            ns = symbol.ContainingNamespace?.IsGlobalNamespace == false
                    ? symbol.ContainingNamespace!.ToDisplayString()
                    : null,
            accessibility = symbol.DeclaredAccessibility.ToString().ToLowerInvariant(),
            signature = symbol.ToDisplayString(SigFormat),
            isStatic = symbol.IsStatic,
            isObsolete = isObsolete,
            obsoleteMessage = obsoleteMessage,
        };

        switch (symbol)
        {
            case IMethodSymbol method:
                if (method.MethodKind is not MethodKind.Constructor)
                    rec.returnType = method.ReturnType.ToDisplayString(FqType);
                rec.parameters = method.Parameters.Select(ToParam).ToList();
                break;
            case IPropertySymbol prop:
                rec.returnType = prop.Type.ToDisplayString(FqType);
                if (prop.Parameters.Length > 0) // indexer
                    rec.parameters = prop.Parameters.Select(ToParam).ToList();
                break;
            case IFieldSymbol field:
                rec.returnType = field.Type.ToDisplayString(FqType);
                break;
            case IEventSymbol evt:
                rec.returnType = evt.Type.ToDisplayString(FqType);
                break;
        }

        sink.Add(rec);
    }

    private static ParamRecord ToParam(IParameterSymbol p) => new()
    {
        type = p.Type.ToDisplayString(FqType),
        name = p.Name,
        optional = p.IsOptional ? true : null,   // only emit when true, to keep JSON tidy
    };

    private static (bool, string?) ReadObsolete(ISymbol symbol)
    {
        var attr = symbol.GetAttributes()
            .FirstOrDefault(a => a.AttributeClass?.Name == "ObsoleteAttribute");
        if (attr is null) return (false, null);
        string? msg = attr.ConstructorArguments.Length > 0
                      && attr.ConstructorArguments[0].Value is string s
            ? s : null;
        return (true, msg);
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

    private static string NameOf(ISymbol symbol)
    {
        if (symbol is IMethodSymbol { MethodKind: MethodKind.Constructor } && symbol.ContainingType is not null)
            return symbol.ContainingType.Name;
        return symbol.Name;
    }
}

// ---------------------------------------------------------------------------
// JSON records.
// ---------------------------------------------------------------------------
internal sealed class SurfaceDocument
{
    public string version { get; set; } = "";
    public List<string> assemblies { get; set; } = new();
    public int symbolCount { get; set; }
    public List<SymbolRecord> symbols { get; set; } = new();
}

internal sealed class SymbolRecord
{
    public string id { get; set; } = "";
    public string kind { get; set; } = "";
    public string name { get; set; } = "";
    public string? declaringType { get; set; }
    public string? ns { get; set; }
    public string accessibility { get; set; } = "";
    public string? signature { get; set; }
    public string? returnType { get; set; }
    public List<ParamRecord>? parameters { get; set; }
    public bool isStatic { get; set; }
    public bool isObsolete { get; set; }
    public string? obsoleteMessage { get; set; }
}

internal sealed class ParamRecord
{
    public string type { get; set; } = "";
    public string name { get; set; } = "";
    public bool? optional { get; set; }
}
