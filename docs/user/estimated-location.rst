Estimated Location
==================

.. image:: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/is-estimated-flag.png
    :target: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/is-estimated-flag.png
    :alt: Estimated location flag

.. important::

    The **Estimated Location** feature is **disabled by default**.

    Before enabling the WHOIS-based flow, the :ref:`WHOIS Lookup feature
    <controller_setup_whois_lookup>` must be enabled. Then set
    :ref:`OPENWISP_CONTROLLER_ESTIMATED_LOCATION_ENABLED` to ``True``.

    The BSSID-based flow is independent from WHOIS and is also **disabled
    by default**. It requires the :ref:`Google Geolocation API key
    <openwisp_controller_google_geolocation_api_key>` and can be enabled
    globally with
    :ref:`OPENWISP_CONTROLLER_BSSID_ESTIMATED_LOCATION_ENABLED` or per
    organization.

.. contents:: **Table of contents**:
    :depth: 1
    :local:

Overview
--------

This feature automatically creates or updates a device's location based on
latitude and longitude information retrieved from the :doc:`whois`
feature.

When BSSID Estimated Location is also enabled, OpenWISP prefers nearby
WiFi access points scanned by OpenWrt devices to estimate a more precise
location, and falls back to WHOIS when a BSSID scan does not produce
coordinates. See :ref:`bssid_estimated_location` below.

It is very useful for those users who have devices scattered across
different geographic regions and would like some help to place the devices
on the map, while being gently reminded to improve the precision of the
location with a direct link for doing so.

It also significantly reduces the effort required to assign a geographic
location manually when many devices are deployed in large buildings like
schools, offices, hospitals, libraries, etc. Improve the precision of the
estimated location just once and all the other devices sharing the same
public IP will automatically inherit the same location.

The feature is not useful in the following scenarios:

- Most devices are deployed in one single location.
- Most devices are mobile (e.g. moving vehicles).

.. _bssid_estimated_location:

BSSID Estimated Location
------------------------

BSSID Estimated Location is an optional feature, disabled by default and
independent from WHOIS. It works only with OpenWrt devices which have a
working OpenWrt device connection, and requires a Google Geolocation API
key:

1. Set :ref:`OPENWISP_CONTROLLER_GOOGLE_GEOLOCATION_API_KEY
   <openwisp_controller_google_geolocation_api_key>`.
2. Optionally set
   :ref:`OPENWISP_CONTROLLER_BSSID_ESTIMATED_LOCATION_ENABLED
   <openwisp_controller_bssid_estimated_location_enabled>` to ``True`` to
   enable it by default for organizations.
3. Restart the application or containers.
4. Enable **BSSID Estimated Location Enabled** in the organization
   geographic settings, or through the organization geo settings REST API.

When enabled, OpenWISP asks the device to scan all enabled radios and
sends the strongest nearby BSSIDs (between 3 and 10) to the Google
Geolocation API. SSIDs are never sent to the external provider.

The BSSID scan is performed automatically when a device is created, when
its ``last_ip`` changes, when its connection starts working, and when
WHOIS data is refreshed. A device is scanned only once while its automatic
estimated location remains valid; it can be scanned again when there is
evidence the device may have moved, such as a WHOIS update.

If only BSSID Estimated Location is enabled, BSSID geolocation runs by
itself. If both BSSID and WHOIS Estimated Location are enabled, BSSID is
tried first and WHOIS is used as a fallback when BSSID scanning or the
external request fails. Devices sharing the same public ``last_ip`` keep
sharing the same estimated location, and a successful BSSID scan updates
that shared location. Manually set locations are never overwritten.

Failures are retried up to 10 times with exponential backoff. When BSSID
geolocation refines an estimated location that was already created (for
example by WHOIS), the improvement is applied without sending a duplicate
notification.

Visibility of Estimated Status
------------------------------

The estimated status of a location is visible in the admin interface in
several ways:

- The location name will mention the *IP address* from which it was
  estimated.
- A *warning message* appears at the top of the location list page as in
  the image below.

  .. image:: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/estimated-warning.png
      :target: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/estimated-warning.png
      :alt: Estimated location warning

- The *Is Estimated?* flag is displayed both in the location list page and
  in the location detail page, as in the images below.

  .. image:: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/admin-list.png
      :target: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/admin-list.png
      :alt: Estimated location admin list

  .. image:: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/is-estimated-flag.png
      :target: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/is-estimated-flag.png
      :alt: Estimated location flag

- The device list page also allows filtering devices which are associated
  with estimated locations as shown in the image below.

  .. image:: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/filter-devices-by-estimated-location.png
      :target: https://raw.githubusercontent.com/openwisp/openwisp-controller/docs/docs/1.3/estimated-locations/filter-devices-by-estimated-location.png
      :alt: Filter devices associated to estimated locations

Any change to the geographic coordinates of an estimated location will set
the ``is_estimated`` field to ``False``.

When manually increasing the precision of estimated locations, it is
highly recommended to also change the auto-generated location name.

In the REST API, the ``is_estimated`` field is visible in the :ref:`Device
Location <device_location_estimated>`, :ref:`Location list
<location_list_estimated>`, :ref:`Location Detail
<location_detail_estimated>` and :ref:`Location list (GeoJSON)
<location_geojson_estimated>` endpoints if the feature is enabled. The
field can also be used for filtering in the location list endpoints,
including the GeoJSON endpoint, and in the :ref:`Device List
<device_list_estimated_filters>`.

Triggers and Record Management
------------------------------

The feature is triggered automatically when all the following conditions
are met:

- A WHOIS lookup is performed.
- The last IP is a public IP address.
- Both WHOIS lookup and Estimated Location features are enabled for the
  device's organization.

If no matching location exists, a new estimated location is created using
coordinates from the WHOIS record. If an estimated location already
exists, it will be updated with the new coordinates.

If another device with the same IP already has a location, the system will
assign the same location for any device having the same IP and not being
assigned to any other location.

If two devices share the same IP and are assigned to the same location,
and one of them updates its last IP, the system will create a new
estimated location for that device.

When WHOIS records are updated as described in :ref:`the WHOIS Lookup
section <controller_whois_auto_management>`, any related estimated
location will also be updated, if needed and only if the estimated
location has not been manually modified to increase precision.

Notifications
-------------

Notifications are created in the following cases:

- A new estimated location is created for the first time.
- When multiple devices with the same IP have different locations
  assigned, administrators are notified and encouraged to manually resolve
  the ambiguity.
- WHOIS data indicates a different geographic area, unless the estimated
  location has been manually refined.

If a device's public IP address changes but its location stays the same,
the system updates the location silently without sending a notification.
