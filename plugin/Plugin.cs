using MediaBrowser.Common.Plugins;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.HouseSearch;

/// <summary>Asks the house picks companion to file local title cards before a household search runs.</summary>
public sealed class Plugin : BasePlugin
{
    public Plugin()
    {
        var assembly = typeof(Plugin).Assembly;
        SetAttributes(assembly.Location, Path.GetDirectoryName(assembly.Location)!, assembly.GetName().Version!);
    }

    public override string Name => "House Search";
    public override string Description => "Primes the local catalogue for a signed-in household search.";
    public override Guid Id => new("ae9c90aa-7282-47ea-87e3-19d7bd4cde69");
}

/// <summary>Adds <see cref="HouseSearchFilter"/> as a global MVC action filter through Jellyfin's plugin hook.</summary>
public sealed class PluginServiceRegistrator : IPluginServiceRegistrator
{
    public void RegisterServices(IServiceCollection serviceCollection, IServerApplicationHost applicationHost)
        => serviceCollection.Configure<MvcOptions>(options => options.Filters.Add(new HouseSearchFilter()));
}
