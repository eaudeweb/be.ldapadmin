''' LDAP connection module '''

import contextlib
from datetime import datetime, timezone
import json
import logging
import random
import re
import base64
from copy import deepcopy
from string import ascii_lowercase, digits, ascii_letters
import ldap
import ldap.filter
from ldap.ldapobject import LDAPObject
from ldap.resiter import ResultProcessor
from functools import wraps
from be.ldapadmin.constants import LDAP_PROTOCOL
from be.ldapadmin.logic_common import split_to_list

log = logging.getLogger(__name__)

ENABLE_ACCOUNT = "ENABLE_ACCOUNT"
DISABLE_ACCOUNT = "DISABLE_ACCOUNT"
RESET_ACCOUNT = "RESET_ACCOUNT"

ADD_TO_ORG = "ADD_TO_ORG"
REMOVED_FROM_ORG = "REMOVED_FROM_ORG"

ADD_PENDING_TO_ORG = "ADD_PENDING_TO_ORG"
REMOVED_PENDING_FROM_ORG = "REMOVED_PENDING_FROM_ORG"

ADDED_TO_ROLE = "ADDED_TO_ROLE"
REMOVED_FROM_ROLE = "REMOVED_FROM_ROLE"
EDITED_ROLE_MEMBERSHIP_TYPE = "EDITED_ROLE_MEMBERSHIP_TYPE"

ADDED_AS_ROLE_OWNER = "ADDED_AS_ROLE_OWNER"
REMOVED_AS_ROLE_OWNER = "REMOVED_AS_ROLE_OWNER"

ADDED_AS_PERMITTED_PERSON = "ADDED_AS_PERMITTED_PERSON"
REMOVED_AS_PERMITTED_PERSON = "REMOVED_AS_PERMITTED_PERSON"

ADDED_AS_PERMITTED_SENDER = "ADDED_AS_PERMITTED_SENDER"
REMOVED_AS_PERMITTED_SENDER = "REMOVED_AS_PERMITTED_SENDER"

SET_AS_ALTERNATE_ROLE_LEADER = "SET_AS_ALTERNATE_ROLE_LEADER"
UNSET_AS_ALTERNATE_ROLE_LEADER = "UNSET_AS_ALTERNATE_ROLE_LEADER"

SET_AS_ROLE_LEADER = "SET_AS_ROLE_LEADER"
UNSET_AS_ROLE_LEADER = "UNSET_AS_ROLE_LEADER"

# Modification Records added to organisation record
ADDED_MEMBER_TO_ORG = "ADDED_MEMBER_TO_ORG"
ADDED_PENDING_MEMBER_TO_ORG = "ADDED_MEMBER_TO_ORG"
REMOVED_MEMBER_FROM_ORG = "REMOVED_MEMBER_FROM_ORG"
CREATED_ORG = "CREATED_ORG"
EDITED_ORG = "EDITED_ORG"
REMOVED_PENDING_MEMBER_FROM_ORG = "REMOVED_PENDING_MEMBER_FROM_ORG"
RENAMED_ORGANISATION = "RENAMED_ORGANISATION"

LDAP_TIMEOUT = 10

LDAP_USER_SCHEMA = {
    'first_name': 'givenName',
    'last_name': 'sn',
    'full_name': 'cn',
    'full_name_native': 'displayName',
    # a field with ASCII transliterations of the name to assist search
    'search_helper': 'businessCategory',
    'job_title': 'title',
    'email': 'mail',
    'phone': 'telephoneNumber',
    'mobile': 'mobile',
    'organisation': 'o',
    'department': 'departmentNumber',
    'postal_address': 'postalAddress',
    'fax': 'facsimileTelephoneNumber',
    'url': 'labeledURI',
    'status': 'employeeType',
    # reason to create the account, mapped in the user interface edit form
    'reasonToCreate': 'reasonToCreate',
    # date when user was informed that account will be disabled
    'employeeNumber': 'pending_disable',
    # user to role membership type
    'membershipType': 'destinationIndicator',
}

# actually operational ldap attributes
OPERATIONAL_SCHEMA = {
    'uid': 'uid',  # place it here, since not editable
    'createTimestamp': 'createTimestamp',
    'modifyTimestamp': 'modifyTimestamp',
    'pwdChangedTime': 'pwdChangedTime',
}

LDAP_ORG_SCHEMA = {
    'name': 'o',
    # 'name_native': 'physicalDeliveryOfficeName',
    'phone': 'telephoneNumber',
    'fax': 'facsimileTelephoneNumber',
    'url': 'labeledURI',
    # 'postal_address': 'postalAddress',
    'street': 'street',
    'po_box': 'postOfficeBox',
    'postal_code': 'postalCode',
    'country': 'c',
    'locality': 'l',
    'email': 'mail',
}

DISABLE_USER_SCHEMA = {
    'metadata': 'registeredAddress',
    'status': 'employeeType',
}

ACCEPTED_SEARCH_FIELDS = {
    'uid': {
        'label': 'UID',
        'ldap_filter': '(uid=*%s*)',
    },
    'cn': {
        'label': 'Full name',
        'ldap_filter': '(cn=*%s*)',
    },
    'givenName': {
        'label': 'First name',
        'ldap_filter': '(givenName=*%s*)',
    },
    'sn': {
        'label': 'Last name',
        'ldap_filter': '(sn=*%s*)',
    },
    'ASCIIname': {
        'label': 'ASCII name',
        'ldap_filter': '(businessCategory=*%s*)',
    },
    'fullNameNative': {
        'label': 'Full name (native language)',
        'ldap_filter': '(displayName=*%s*)',
    },
    'mail': {
        'label': 'Email address',
        'ldap_filter': '(mail=*%s*)',
    },
}

VALID_PERMITTEDSENDER = lambda x: x in (
    'owners', 'members', 'anyone') or '@' in x


class InvalidPermittedSender(Exception):
    pass


class RoleNotFound(Exception):
    pass


class UserNotFound(Exception):
    pass


class NameAlreadyExists(Exception):
    pass


class EmailAlreadyExists(Exception):
    pass


class OrgRenameError(Exception):
    pass


class RoleRenameError(Exception):
    pass


editable_user_fields = sorted(LDAP_USER_SCHEMA)
editable_org_fields = list(LDAP_ORG_SCHEMA)  # TODO + ['organisation_links']


def log_ldap_exceptions(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ldap.LDAPError:
            log.exception("Uncaught exception from LDAP")
            raise
    return wrapper


def generate_action_id():
    return "".join(random.sample(ascii_lowercase, 20))


def decode_membership_type(encoded_mt):
    role_id, mt = base64.b64decode(encoded_mt).decode('utf-8').split(':')
    return role_id, mt


def parse_membership_type(mt) -> dict:
    result = {}

    if mt:
        entries = [x for x in mt.split(', ') if x.startswith('MT:')]
        for entry in entries:
            split_entry = entry.split(':')
            if len(split_entry) == 2:
                role_name, mt = decode_membership_type(split_entry[-1])
            else:
                role_name, mt = split_entry[1:]
            result[role_name] = mt

    return result

def _to_bytes(values):
    """LDAP attribute values as bytes; python-ldap 3 rejects str."""
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        values = [values]
    return [v.encode('utf-8') if isinstance(v, str) else v for v in values]


class BytesValuesMixin:
    """Encode str attribute values on add and modify."""

    def add_ext(self, dn, modlist, serverctrls=None, clientctrls=None):
        modlist = [(attr, _to_bytes(values)) for attr, values in modlist]
        return super().add_ext(dn, modlist, serverctrls, clientctrls)

    def modify_ext(self, dn, modlist, serverctrls=None, clientctrls=None):
        modlist = [(op, attr, _to_bytes(values)) for op, attr, values in modlist]
        return super().modify_ext(dn, modlist, serverctrls, clientctrls)


class LDAPConnection(BytesValuesMixin, LDAPObject):
    pass


class StreamingLDAPObject(BytesValuesMixin, LDAPObject, ResultProcessor):
    """ Useful in getting more results by bypassing
        results size restrictions"""
    pass


class UsersDB(object):
    user_schema = LDAP_USER_SCHEMA
    org_schema = LDAP_ORG_SCHEMA

    def __init__(self, **config):
        self.conn = self.connect(config['ldap_server'])
        self._encoding = config.get('encoding', 'utf-8')
        self._user_rdn = config.get('users_rdn', 'uid')
        self._user_dn_suffix = config.get(
            'users_dn',
            'ou=Users,ou=DATA,ou=america,o=IRCusers,dc=CIRCA,dc=local')
        self._org_dn_suffix = config.get(
            'orgs_dn',
            'ou=IRCorganisations,dc=CIRCA,dc=local')
        self._role_dn_suffix = config.get(
            'roles_dn', 'ou=DATA,ou=america,o=IRCroles,dc=CIRCA,dc=local')
        self._bound = False

        # this is the userid that interacts with the system
        self._author = config.get('author', 'unknown user')

    @log_ldap_exceptions
    def connect(self, server):
        info = server.split(':')
        if (len(info) == 2):
            if info[1] == '389':
                server = info[0]
        ldap.set_option(ldap.OPT_X_TLS_REQUIRE_CERT, ldap.OPT_X_TLS_NEVER)
        if LDAP_PROTOCOL == 'ldaps':
            conn = StreamingLDAPObject('ldaps://' + server)
        else:
            conn = LDAPConnection('ldap://' + server)
        conn.protocol_version = ldap.VERSION3
        conn.timeout = LDAP_TIMEOUT

        conn.whoami_s()

        return conn

    def _role_dn(self, role_id):
        if role_id is None:
            id_bits = []
        else:
            id_bits = role_id.split('-')

        dn_start = ''
        for c in range(len(id_bits), 0, -1):
            dn_start += 'ou=%s,' % '-'.join(id_bits[:c])
        return dn_start + self._role_dn_suffix

    def _role_id(self, role_dn):
        role_dn = self._to_str(role_dn)
        if role_dn == self._role_dn_suffix:
            return None
        assert role_dn.endswith(',' + self._role_dn_suffix)
        role_dn_start = role_dn[: - (len(self._role_dn_suffix) + 1)]
        dn_bits = role_dn_start.split(',')

        dn_bits.reverse()
        current_bit = None
        for bit in dn_bits:
            assert bit.startswith('ou=')
            bit = bit[len('ou='):]
            if current_bit is None:
                assert '-' not in bit
            else:
                assert bit.startswith(current_bit + '-')
                assert '-' not in bit[len(current_bit) + 1:]
            current_bit = bit
        return current_bit

    def _role_id_no_check(self, role_dn):
        """ Same as _role_id, but no checkups, for faster processing """
        m = re.match(r'ou=([^,]*)', self._to_str(role_dn))
        assert m, "Invalid role DN: %s" % role_dn
        return m.groups()[0]

    def _role_id_parent(self, role_dn):
        """ Returns parent role_id from dn, if existing, else None """
        match = re.match(r'ou=[^,]*,ou=([^,]*),', self._to_str(role_dn))
        if match:
            parent = match.groups()[0]
            if parent != 'DATA':
                return parent
        return None

    def _ancestor_roles_dn(self, role_dn):
        """
        Given a subrole dn, returns a list of all ancestors. First is
        the given subrole, then the ancestors, with last element the top-most
        one.
        """

        # Example usage::
        #     >>> self._ancestor_roles_dn(
        #     ...   "ou=eionet-group,ou=eionet,ou=Roles,o=EIONET,l=Europe")
        #     ['ou=eionet-group,ou=Roles,o=EIONET,l=Europe',
        #      'ou=eionet,ou=Roles,o=EIONET,l=Europe']

        assert role_dn.endswith(',' + self._role_dn_suffix), "Invalid Role DN"
        role_dn_start = role_dn[: - (len(self._role_dn_suffix) + 1)]
        dn_bits = role_dn_start.split(',')
        dn_bits.reverse()

        ancestors = []
        accumulator = self._role_dn_suffix
        for bit in dn_bits:
            assert bit.startswith('ou=')
            accumulator = bit + "," + accumulator
            ancestors.insert(0, accumulator)

        return ancestors

    def _user_dn(self, user_id, rdn_value=None):
        """
        When constructing a new user DN in a non-uid RDN scheme (e.g. infoMAP)
        we also need the value to concat to base dn; that is the only case
        when rdn_value is required and used

        """
        assert ',' not in user_id
        if self._user_rdn in ('', 'uid'):
            return str('uid=%s,%s' % (user_id, self._user_dn_suffix))
        else:
            # custom RDN branch
            result = self.conn.search_s(
                self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                filterstr=("(uid=%s)" % user_id))
            if len(result) > 1:
                raise AssertionError("Duplicate user with uid %s" % user_id)
            elif not result:
                # non-existing user, creating DN
                dn = "%s=%s,%s" % (self._user_rdn, rdn_value,
                                   self._user_dn_suffix)
            else:
                dn, attr = result[0]
            return str(dn)

    def _user_id(self, user_dn, attr={}):
        """
        Get uid from dn.

        @param attr not needed by LDAP schema (where rdn is uid),
        hack for info-rac
        """
        user_dn = self._to_str(user_dn)
        assert user_dn.endswith(',' + self._user_dn_suffix)

        if user_dn.startswith('uid='):
            user_id = user_dn[len('uid='): - (len(self._user_dn_suffix) + 1)]
        elif 'uid' in attr:
            # e.g. infoMAP LDAP, attr-s already fetched and passed here
            user_id = self._to_str(attr['uid'][-1])
        else:
            # e.g. infoMAP LDAP, we need to fetch uid attribute of user
            result = self.conn.search_s(user_dn, ldap.SCOPE_BASE,
                                        attrlist=('uid',))
            assert len(result) == 1, "Not found dn: %s" % user_dn
            dn, attr = result[0]
            user_id = self._to_str(attr['uid'][-1])

        assert ',' not in user_id
        return user_id

    def _org_dn(self, org_id):
        if org_id is None:
            return self._org_dn_suffix
        else:
            if ',' in org_id:
                log.error('Invalid LDAP organisation id %s' % org_id)
            return 'cn=' + org_id + ',' + self._org_dn_suffix

    def _org_id(self, org_dn):
        org_dn = self._to_str(org_dn)
        assert org_dn.endswith(',' + self._org_dn_suffix)
        assert org_dn.startswith('cn=')
        org_id = org_dn[len('cn='): - (len(self._org_dn_suffix) + 1)]
        if ',' in org_id:
            log.error('Invalid LDAP organisation id %s' % org_id)
        return org_id

    @staticmethod
    def _to_str(value):
        """Convert bytes to str if needed (python-ldap compat)"""
        if isinstance(value, bytes):
            return value.decode('utf-8')
        return value

    def _unpack_user_info(self, dn, attr):
        dn = self._to_str(dn)
        out = {'dn': dn, 'id': self._user_id(dn, attr)}

        unpack_these = {}
        for d in (self.user_schema, OPERATIONAL_SCHEMA, DISABLE_USER_SCHEMA):
            for k, v in d.items():
                unpack_these[k] = v

        for name, ldap_name in unpack_these.items():
            if ldap_name in attr:
                if ldap_name.endswith('Timestamp'):
                    try:
                        ts_value = self._to_str(attr[ldap_name][0])
                        out[name] = datetime.strptime(
                            ts_value[:14] + "Z", '%Y%m%d%H%M%SZ')
                    except ValueError:
                        out[name] = self._to_str(attr[ldap_name][0])
                else:
                    # some have more, e.g. multiple orgs in "o" property, use
                    # join
                    out[name] = ', '.join(
                        self._to_str(v) for v in attr[ldap_name])
                    if name == 'uid':
                        out[name] = str(out[name])
            else:
                out[name] = ""

        return out

    def _unpack_org_info(self, dn, attr, invalid=False, inexistent=False):
        if invalid:
            out = {'dn': dn,
                   'id': 'INVALID ORGANISATION %s' % self._org_id(dn)}
        elif inexistent:
            out = {'dn': dn,
                   'id': 'INEXISTENT ORGANISATION %s' % self._org_id(dn)}
        else:
            out = {'dn': dn, 'id': self._org_id(dn)}
        for name, ldap_name in self.org_schema.items():
            if ldap_name in attr:
                out[name] = self._to_str(attr[ldap_name][0])
            else:
                out[name] = ""
        return out

    @log_ldap_exceptions
    def role_names_in_role(self, role_id):
        """
        Returns a mapping of `sub_role_id` to `description` for subroles
        of `role_id`.
        """

        query_dn = self._role_dn(role_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_ONELEVEL,
            filterstr='(objectClass=role)',
            attrlist=('description',)
        )

        out = {}
        for dn, attr in result:
            values = attr.get('description', [''])
            out[self._role_id(dn)] = self._to_str(values[0])
        return out

    @log_ldap_exceptions
    def role_infos_in_role(self, role_id):
        """
        Returns a mapping of `sub_role_id` to `role_info` for subroles
        of `role_id`.
        """

        query_dn = self._role_dn(role_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_ONELEVEL,
            filterstr='(objectClass=role)',
            attrlist=('description', 'owner', 'permittedSender',
                      'permittedPerson', 'leaderMember', 'alternateLeader',
                      'l', 'postalAddress', 'postOfficeBox', 'businessCategory')
        )

        out = {}
        for dn, attr in result:
            out[self._role_id(dn)] = self._unpack_role_info(attr)

        return out

    @log_ldap_exceptions
    def filter_roles(
            self, pattern, prefix_dn=None,
            filterstr='(objectClass=role)', attrlist=()):
        """
        Returns all roles matching `pattern`.
        We can use `prefix_dn` to restrict searching pool and/or filterstr
        Returns list of tuples, with role_id and attrs in `attrlist`

        """
        query_dn = self._role_dn_suffix
        if prefix_dn:
            query_dn = prefix_dn + ',' + query_dn
        result = self.conn.search_s(query_dn, ldap.SCOPE_SUBTREE,
                                    filterstr=filterstr, attrlist=attrlist)

        pattern = pattern.lower()
        for ch in pattern:
            if ch not in ascii_lowercase + '-*':
                return set()

        if not pattern:
            return set()

        pattern = pattern.replace('-', r'\b\-\b').replace('*', r'.*')
        pattern = r'\b' + pattern + r'\b'
        compiled_pattern = re.compile(pattern)

        out = []
        in_out = set()
        for dn, attr in result:
            role_id = self._role_id(dn)
            if role_id is None:
                continue

            if compiled_pattern.search(role_id.lower()) is not None:
                if role_id not in in_out:
                    out.append((role_id, attr))
                    in_out.add(role_id)

        return out

    def _query(self, dn):
        return self.conn.search_s(dn, ldap.SCOPE_BASE)[0][1]

    @log_ldap_exceptions
    def members_in_role_and_subroles(self, role_id):
        """
        Returns a dictionary with 'user' and 'org' as keys, and lists of
        `user_id` or `org_id` as values - direct AND descending members
        of role `role_id`.

        """

        query_dn = self._role_dn(role_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_BASE,
            filterstr='(objectClass=role)',
            attrlist=('uniqueMember',))

        out = {'users': [], 'orgs': []}
        for dn, attr in result:
            # ignore blank member DNs
            members = [self._to_str(m) for m in attr.get('uniqueMember', []) if m]
            out['users'].extend(
                map(self._user_id,
                    filter(lambda x: x.endswith(self._user_dn_suffix),
                           members)))
            out['orgs'].extend(
                map(self._org_id,
                    filter(lambda x: x.endswith(self._org_dn_suffix),
                           members)))

        return out

    @log_ldap_exceptions
    def members_in_subroles_with_source(self, role_id):
        """
        Similar to :py:meth:`~.UsersDb.members_in_role_and_subroles`
        but also supplies user role actual memberships (list).
        Returns of list of tuples, e.g., indexed in a dict by users/orgs
        {'users':
            [('circa21', ['environment-staff', 'extranet-testrole']), ..],
         'orgs':
            [..]
        }

        """
        def diff(l1, l2):
            return list(set(l1) - set(l2))

        query_dn = self._role_dn(role_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_SUBTREE,
            filterstr='(objectClass=role)',
            attrlist=('uniqueMember',))

        preout = {'users': {}, 'orgs': {}}
        result.sort(key=lambda x: x[0])
        roles = {}
        for dn, attr in result:
            mbs = [self._to_str(m) for m in attr.get('uniqueMember', []) if m]
            crt_id = self._role_id_no_check(dn)
            roles[crt_id] = \
                {
                    'users': list(map(self._user_id,
                                 filter(
                                     lambda x: x.endswith(
                                         self._user_dn_suffix), mbs))),
                    'orgs': list(map(
                        self._org_id,
                        filter(lambda x: x.endswith(self._org_dn_suffix),
                               mbs)))
            }
            parent = self._role_id_parent(dn)
            if parent and parent in roles:
                roles[parent]['users'] = diff(roles[parent]['users'],
                                              roles[crt_id]['users'])
                roles[parent]['orgs'] = diff(roles[parent]['orgs'],
                                             roles[crt_id]['orgs'])

        for role, members in roles.items():
            for user in members['users']:
                preout['users'].setdefault(user, []).append(role)
            for org in members['orgs']:
                preout['orgs'].setdefault(org, []).append(role)

        return {'users': preout['users'].items(),
                'orgs': preout['orgs'].items()}

    @log_ldap_exceptions
    def members_in_role(self, role_id):
        """
        Returns a dictionary with 'user' and 'org' as keys, and lists of
        `user_id` or `org_id` as values - direct members of role `role_id`.
        """

        query_dn = self._role_dn(role_id)

        def member_tuples_from_result(result):
            out = set()
            for dn, attr in result:
                for member_dn in attr.get('uniqueMember', []):
                    member_dn = self._to_str(member_dn)
                    if not member_dn:
                        # ignore blank member DNs
                        continue
                    if member_dn.endswith(self._org_dn_suffix):
                        out.add(('orgs', self._org_id(member_dn)))
                    elif member_dn.endswith(self._user_dn_suffix):
                        out.add(('users', self._user_id(member_dn)))
                    # else ignore the record
            return out

        # first, get all user ids in this role
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_BASE,
            filterstr='(objectClass=role)',
            attrlist=('uniqueMember',))
        all_members = member_tuples_from_result(result)

        # then get all user ids in sub-roles
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_ONELEVEL,
            filterstr='(objectClass=role)',
            attrlist=('uniqueMember',))
        members_in_sub_roles = member_tuples_from_result(result)

        # and return only users that are *not* in sub-roles
        out = {'users': [], 'orgs': []}
        for member_type, member_id in (all_members - members_in_sub_roles):
            out[member_type].append(member_id)
        return out

    @log_ldap_exceptions
    def user_info(self, user_id):
        """ Returns a dictionary of user information for user `user_id`.  """
        query_dn = self._user_dn(user_id)
        try:
            result = self.conn.search_s(
                query_dn, ldap.SCOPE_BASE,
                filterstr='(objectClass=organizationalPerson)',
                attrlist=(['*'] + list(OPERATIONAL_SCHEMA.values())))
        except ldap.NO_SUCH_OBJECT:
            raise UserNotFound("User '%s' does not exist" % user_id)

        assert len(result) == 1
        dn, attr = result[0]
        assert dn == query_dn

        user_info = self._unpack_user_info(dn, attr)
        user_info['orgs'] = self._search_user_in_orgs(user_id)
        user_info['membership_type'] = parse_membership_type(user_info['membershipType'])

        return user_info

    @log_ldap_exceptions
    def pending_membership(self, user_id):
        """
        Returns a list or organisation ids
        for which member is pending membership
        """
        user_dn = self._user_dn(user_id)
        query_filter = ldap.filter.filter_format(
            '(&(objectClass=organizationGroup)(pendingUniqueMember=%s))',
            (user_dn,))

        result = self.conn.search_s(self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter, attrlist=())
        return [self._org_id(dn) for dn, attr in result]

    @log_ldap_exceptions
    def org_info(self, org_id):
        """
        Returns a dictionary of organisation information for `org_id`.
        """

        query_dn = self._org_dn(org_id)
        invalid = False
        inexistent = False
        try:
            result = self.conn.search_s(query_dn, ldap.SCOPE_BASE)
        except ldap.NO_SUCH_OBJECT:
            inexistent = True
            result = [(query_dn, {})]
        except ldap.INVALID_DN_SYNTAX:
            invalid = True
            result = [(query_dn, {})]

        assert len(result) == 1
        dn, attr = result[0]
        assert dn == query_dn
        return self._unpack_org_info(dn, attr, invalid=invalid,
                                     inexistent=inexistent)

    @log_ldap_exceptions
    def role_info(self, role_id):
        """
        Returns a dictionary describing the role `role_id`.
        """
        query_dn = self._role_dn(role_id)
        return self._role_info(query_dn)

    def _role_info(self, role_dn):
        try:
            result = self.conn.search_s(role_dn, ldap.SCOPE_BASE)
        except ldap.NO_SUCH_OBJECT:
            raise RoleNotFound("Role %r does not exist" % role_dn)

        assert len(result) == 1
        dn, attr = result[0]
        assert dn.lower() == role_dn.lower().strip()
        return self._unpack_role_info(attr)

    def role_exists(self, role_id):
        role_dn = self._role_dn(role_id)
        try:
            self.conn.search_s(role_dn, ldap.SCOPE_BASE)
        except ldap.NO_SUCH_OBJECT:
            return False

        return True

    def _unpack_role_info(self, attr):
        """ return a role info for an object from a result
        """
        description = self._to_str(attr.get('description', [""])[0])
        postalAddress = self._to_str(attr.get('postalAddress', [""])[0]).replace('$', '\n')
        postOfficeBox = self._to_str(attr.get('postOfficeBox', [""])[0])
        isDeactivatedRaw = self._to_str(attr.get('l', ["deactivated:False"])[0])
        isDeactivated = isDeactivatedRaw.lower().split('deactivated:')[-1] == 'true' or False
        extended = self._to_str(attr.get('businessCategory', ['False'])[0])
        extended = extended.lower() == 'true'

        return {
            'description': description,  # this is used as title
            'postalAddress': postalAddress,  # this is used as description
            'postOfficeBox': postOfficeBox,  # this is used as status
            'isDeactivated': isDeactivated,
            'isActivated': not isDeactivated,
            'owner': [self._to_str(v) for v in attr.get('owner', [])],
            'permittedSender': [self._to_str(v) for v in attr.get('permittedSender', [])],
            'permittedPerson': [self._to_str(v) for v in attr.get('permittedPerson', [])],
            'leaderMember': [self._to_str(v) for v in attr.get('leaderMember', [])],
            'alternateLeader': [self._to_str(v) for v in attr.get('alternateLeader', [])],
            'extendedManagement': extended
        }

    @log_ldap_exceptions
    def perform_bind(self, bind_dn, bind_pw):
        try:
            result = self.conn.simple_bind_s(bind_dn, bind_pw)
        except (ldap.INVALID_CREDENTIALS,
                ldap.UNWILLING_TO_PERFORM):
            raise ValueError("Authentication failure")
        assert result[:2] == (ldap.RES_BIND, [])
        self._bound = True

    @log_ldap_exceptions
    def bind_user(self, user_id, user_pw):
        return self.perform_bind(self._user_dn(user_id), user_pw)

    @log_ldap_exceptions
    def existing_usernames(self, usernames):
        """
        Given a list of usernames, returns a generator that iterates
        the usernames already registered.

        """
        query = "(|" + ''.join(["(uid=%s)" % x for x in usernames]) + ")"
        result = self.conn.search_s(self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query, attrlist=())
        for dn, attr in result:
            yield self._user_id(dn, attr)

    @log_ldap_exceptions
    def existing_emails(self, emails):
        """
        Given a list of emails, returns a generator that iterates
        the emails already registered.

        """
        query = "(|" + ''.join(["(mail=%s)" % x for x in emails]) + ")"
        result = self.conn.search_s(self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query, attrlist=('mail',))
        for dn, attr in result:
            yield self._to_str(attr['mail'][0])

    @log_ldap_exceptions
    def create_user(self, new_user_id, user_info):
        """ Create a new user with attributes from `user_info` """
        assert self._bound, "call `perform_bind` before `create_user`"
        log.info("Creating user %r", new_user_id)
        assert type(new_user_id) is str
        for ch in new_user_id:
            assert ch in ascii_lowercase + digits + '_'
        self._update_full_name(user_info)

        attrs = [
            ('objectClass', ['top', 'person', 'organizationalPerson',
                             'inetOrgPerson']),
            ('uid', [new_user_id]),
        ]
        attr_dict = {'uid': new_user_id}

        for name, value in sorted(user_info.items()):
            if value == "":
                continue
            if name == 'email':
                value = split_to_list(value)
                attr_dict[self.user_schema['email']] = value
            else:
                attrs.append(
                    (self.user_schema[name], [value]))
                # for custom RDN branch
                attr_dict[attrs[-1][0]] = attrs[-1][1][0]

        emails = split_to_list(attr_dict[self.user_schema['email']])
        if self.search_user_by_email(emails):
            raise EmailAlreadyExists(emails)
        else:
            modify_statements = []
            for email in emails:
                modify_statements.append(
                    (ldap.MOD_ADD, 'mail', [email]))

        try:
            if self._user_rdn in ('', 'uid'):
                user_dn = self._user_dn(new_user_id)
                result = self.conn.add_s(user_dn, attrs)
                email_result = self.conn.modify_s(user_dn,
                                                  tuple(modify_statements))
            else:  # custom RDN branch
                user_dn = self._user_dn(new_user_id,
                                        rdn_value=attr_dict[self._user_rdn])
                result = self.conn.add_s(user_dn, attrs)
                email_result = self.conn.modify_s(user_dn,
                                                  tuple(modify_statements))

        except ldap.ALREADY_EXISTS:
            raise NameAlreadyExists("User %r already exists" % new_user_id)
        assert result[:2] == (ldap.RES_ADD, [])
        assert email_result[:2] == (ldap.RES_MODIFY, [])

    @log_ldap_exceptions
    def set_user_password(self, user_id, old_pw, new_pw):
        self.user_info(user_id)  # checks that user exists
        log.info("Changing password for user %r", user_id)
        try:
            result = self.conn.passwd_s(self._user_dn(user_id), old_pw, new_pw)
        except ldap.UNWILLING_TO_PERFORM:
            raise ValueError("Authentication failure")
        # ugly hack for backwards compat
        assert result[:2] in ((ldap.RES_EXTENDED, []), (None, None))

    def _update_full_name(self, user_info):
        full_name = '%s %s' % (user_info.get('first_name', ""),
                               user_info.get('last_name', ""))
        user_info['full_name'] = full_name.strip()

    def _user_info_diff(self, user_id, old_info, new_info):
        """Returns a dictionary with only the relevant changes to the user
        (so excluding fields that are not editable in the form, like changelog, membership_type) """
        def pack(value):
            return [value]

        # normalize user_info dictionaries
        old_info = dict(old_info)
        new_info = dict(new_info)
        self._update_full_name(new_info)

        user_emails = old_info.get('email')
        if user_emails:
            user_emails = split_to_list(user_emails)
        else:
            user_emails = []
        new_emails = new_info.get('email')
        if new_emails:
            new_emails = split_to_list(new_emails)
        emails_to_add = list(set(new_emails) - set(user_emails))
        emails_to_remove = list(set(user_emails) - set(new_emails))
        email_info = [(email, ldap.MOD_DELETE) for email in emails_to_remove]
        email_info.extend([(email, ldap.MOD_ADD) for email in emails_to_add])

        # compute delta
        modify_statements = []

        def do(*args):
            modify_statements.append(args)

        for name in editable_user_fields:
            ldap_name = self.user_schema[name]
            if name == 'email':
                for value, mod in email_info:
                    do(mod, ldap_name, pack(value))
            elif name == 'organisation':
                # organisations are treated by their own methods
                # remove_from_org, add_to_org which will be called later
                continue
            elif name == 'membershipType':
                # membershipType is not editable in the form, avoid losing the info
                continue
            else:
                old_value = old_info.get(name, "")
                new_value = new_info.get(name, "")

                if old_value == new_value == '':
                    pass

                elif old_value == '':
                    do(ldap.MOD_ADD, ldap_name, pack(new_value))

                elif new_value == '':
                    do(ldap.MOD_DELETE, ldap_name, [])

                elif old_value != new_value:
                    do(ldap.MOD_REPLACE, ldap_name, pack(new_value))

        # compose output for ldap calls
        out = {}
        user_dn = self._user_dn(user_id)
        if modify_statements:
            out[user_dn] = modify_statements

        return out

    @log_ldap_exceptions
    def set_user_info(self, user_id, new_info):
        old_info = self.user_info(user_id)
        orgs_with_user = self._search_user_in_orgs(user_id)
        user_orgs = old_info.get('organisation')
        if user_orgs:
            user_orgs = split_to_list(user_orgs)
        else:
            user_orgs = []
        existing_orgs = list(set(orgs_with_user).union(set(user_orgs)))
        new_orgs = new_info.get('organisation')
        add_to_orgs = list(set(new_orgs) - set(existing_orgs))
        remove_from_orgs = list(set(existing_orgs) - set(new_orgs))
        diff = self._user_info_diff(user_id, old_info, new_info)
        if not (diff or add_to_orgs or remove_from_orgs):
            return
        # add/remove users from respective organisations
        for org in remove_from_orgs:
            self.remove_from_org(org, [user_id])
        for org in add_to_orgs:
            self.add_to_org(org, [user_id])

        # make changes on the user object (additional to the ones on the org)
        log.info("Modifying info for user %r", user_id)
        for dn, modify_statements in diff.items():
            result = self.conn.modify_s(dn, tuple(modify_statements))
            assert result[:2] == (ldap.RES_MODIFY, [])
        return True

    def _org_info_diff(self, org_id, old_info, new_info):
        def pack(value):
            return [value]

        for name in self.org_schema:
            old_value = old_info.get(name, "")
            new_value = new_info.get(name, "")
            ldap_name = self.org_schema[name]

            if old_value == new_value == '':
                pass

            elif old_value == '':
                yield (ldap.MOD_ADD, ldap_name, pack(new_value))

            elif new_value == '':
                yield (ldap.MOD_DELETE, ldap_name, [])

            elif old_value != new_value:
                yield (ldap.MOD_REPLACE, ldap_name, pack(new_value))

    @log_ldap_exceptions
    def user_organisations(self, user_id):
        """ return organisations the user belongs to """
        filter_tmpl = '(&(objectClass=organizationGroup)(uniqueMember=%s))'
        user_dn = self._user_dn(user_id)
        filterstr = ldap.filter.filter_format(filter_tmpl, (user_dn,))
        result = self.conn.search_s(self._org_dn(None), ldap.SCOPE_SUBTREE,
                                    filterstr=filterstr, attrlist=())
        for dn, attr in result:
            yield dn

    def roles_permittedPerson(self, user_id):
        """ return roles where user is added as permittedPerson """
        filter_tmpl = '(&(objectClass=mailListGroup)(permittedPerson=%s))'
        user_dn = self._user_dn(user_id)
        filterstr = ldap.filter.filter_format(filter_tmpl, (user_dn,))
        result = self.conn.search_s(self._role_dn(None), ldap.SCOPE_SUBTREE,
                                    filterstr=filterstr, attrlist=())
        for dn, attr in result:
            yield dn

    def roles_owner(self, user_id):
        """ return roles where user is owner """
        filter_tmpl = '(&(objectClass=role)(owner=%s))'
        user_dn = self._user_dn(user_id)
        filterstr = ldap.filter.filter_format(filter_tmpl, (user_dn,))
        result = self.conn.search_s(self._role_dn(None), ldap.SCOPE_SUBTREE,
                                    filterstr=filterstr, attrlist=())
        for dn, attr in result:
            yield dn

    @log_ldap_exceptions
    def reset_user_roles(self, user_id):
        """ Remove all the roles of the user the user from LDAP

        It also deletes the references:
         - roles, organisations, owner/permittedPerson in roles

        It saves these information in the registeredAddress field.
        """

        assert self._bound, "call `perform_bind` before `disable_user`"

        roles = self.list_member_roles("user", user_id)
        for role in roles:
            # it does when it deletes parent role first,
            # for a leaf role in the role tree
            try:
                self.remove_from_role(role, "user", user_id)
            except ValueError:
                # log.warning("Could not remove role %s for user %s",
                #             role, user_id)
                continue
        roles_p = [self._role_id(dn)
                   for dn in self.roles_permittedPerson(user_id)]
        for role in roles_p:
            self.remove_permittedPerson(role, user_id)
        roles_owner = [self._role_id(dn) for dn in self.roles_owner(user_id)]
        for role in roles_owner:
            self.remove_role_owner(role, user_id)

        log.info("Reseting user %r", user_id)

        user_dn = self._user_dn(user_id)
        user_info = self.user_info(user_id)

        self.add_change_record(user_dn, RESET_ACCOUNT, {
            'email': user_info['email'],
            'roles': list(roles),
            'roles_permittedPerson': list(roles_p),
            'roles_owner': list(roles_owner),
        })

    @log_ldap_exceptions
    def disable_user(self, user_id):
        """ Disables the user from LDAP

        It also deletes the references:
         - roles, organisations, owner/permittedPerson in roles

        It saves these information in the registeredAddress field.
        It sets the employeeType field to disabled, to signify that the
        user is disabled.
        It resets the password to a random string, so it disables login.

        """
        # TODO: test if the user isn't already disabled, what to do then?

        assert self._bound, "call `perform_bind` before `disable_user`"
        organisations = [self._org_id(org) for org in
                         self.user_organisations(user_id)]
        for org_id in organisations:
            self.remove_from_org(org_id, [user_id])

        user_info = self.user_info(user_id)
        roles = self.list_member_roles("user", user_id)
        for role in roles:
            # it does when it deletes parent role first,
            # for a leaf role in the role tree
            try:
                self.remove_from_role(role, "user", user_id)
            except ValueError:
                # log.warning("Could not remove role %s for user %s",
                #             role, user_id)
                continue
        roles_p = [self._role_id(dn)
                   for dn in self.roles_permittedPerson(user_id)]
        for role in roles_p:
            self.remove_permittedPerson(role, user_id)
        roles_owner = [self._role_id(dn) for dn in self.roles_owner(user_id)]
        for role in roles_owner:
            self.remove_role_owner(role, user_id)

        log.info("Disabling user %r", user_id)

        user_dn = self._user_dn(user_id)
        self.add_change_record(user_dn, DISABLE_ACCOUNT, {
            'email': user_info['email'],
            'organisations': organisations,
            'roles': list(roles),
            'roles_permittedPerson': list(roles_p),
            'roles_owner': list(roles_owner),
            'membership_type': user_info['membership_type'],
        })

        result = self.conn.modify_s(
            self._user_dn(user_id),
            [
                (ldap.MOD_REPLACE, 'employeeType', 'disabled'),
            ]
        )
        assert result[:2] == (ldap.RES_MODIFY, [])

        # Make a new 20 chars password, it effectively disables login of users
        chars = ascii_letters + digits
        new_pw = "".join([random.choice(chars) for x in range(20)])
        result = self.conn.passwd_s(self._user_dn(user_id), None, new_pw)
        assert result[:2] in ((ldap.RES_EXTENDED, []), (None, None))

    def _get_metadata(self, rec_dn):
        """ Get the registeredAddress field, json decoded

        We abuse the registeredAddress to save various information (metadata)
        """
        try:
            result = self.conn.search_s(
                rec_dn,
                ldap.SCOPE_BASE,
                # filterstr='(objectClass=organizationalPerson)',
                attrlist=(['*'] + list(DISABLE_USER_SCHEMA.values())))
        except ldap.NO_SUCH_OBJECT:
            raise UserNotFound("Record '%s' does not exist" % rec_dn)

        assert len(result) == 1
        dn, attr = result[0]
        assert dn == rec_dn

        # Save the modification details in the registeredAddress field
        ra = attr.get('registeredAddress')
        if not ra:
            ra = "[]"
        else:
            ra = ra[0]
        ra = json.loads(ra)
        return ra

    def _save_metadata(self, rec_dn, metadata):
        """ Save a python object (json serializable) in the
        registeredAddress field

        """
        result = self.conn.modify_s(
            rec_dn, [
                (ldap.MOD_REPLACE, 'registeredAddress',
                 json.dumps(metadata)),
            ]
        )
        assert result[:2] == (ldap.RES_MODIFY, [])

    @log_ldap_exceptions
    def add_change_record(self, rec_dn, record_type, data=None):
        """ Add a new record entry to the changelog that we keep
        for each user
        """
        if not data:
            data = {}
        old_records = self._get_metadata(rec_dn)
        utc_now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        timestamp = utc_now.isoformat()
        if '+' not in timestamp:
            timestamp += '+00:00'
        record = {
            'action': record_type,
            'timestamp': timestamp,
            'author': self._author,
            'data': data,
            'action_id': getattr(self, '_v_action_id', generate_action_id()),
        }
        old_records.append(record)
        self._save_metadata(rec_dn, old_records)

    def _get_email_for_disabled_user(self, metadata):
        email = None
        rec = None
        # search for the last disable record that has an email address
        for rec in reversed(metadata):  # new info is always appended
            if rec['action'] == DISABLE_ACCOUNT:
                email = rec['data']['email']
                break

        return email

    @log_ldap_exceptions
    def get_email_for_disabled_user_dn(self, user_dn):
        metadata = self._get_metadata(user_dn)
        return self._get_email_for_disabled_user(metadata)

    @log_ldap_exceptions
    def get_disabled_users(self):
        """ Returns a list of user infos for users that have been disabled
        """

        result = self.conn.search_s(
            self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
            filterstr=("(employeeType=disabled)"))

        out = []
        for user_dn, attr in result:
            out.append(self._unpack_user_info(user_dn, attr))

        return out

    @log_ldap_exceptions
    def enable_user(self, user_id, restore_roles=False):
        """ Enables the user, after it has been disabled

        It sets back the employeeType field to empty string.
        It resets the email address
        It adds the action info to the registeredAddress field
        With restore_roles it re-adds what disable_user removed and returns
        the restored items per kind, plus the skipped (deleted) roles.
        """
        assert self._bound, "call `perform_bind` before `disable_user`"
        user_dn = self._user_dn(user_id)

        meta = self._get_metadata(user_dn)

        log.info("Enabling user %r", user_id)

        # search for the last disable record that has an email address
        rec = None
        for rec in reversed(meta):  # new info is always appended
            if rec['action'] == DISABLE_ACCOUNT:
                break
        else:
            rec = None

        assert rec is not None, ("The user can't be enabled, was not "
                                 "properly disabled")

        data = rec['data']
        restored = {'organisations': [], 'roles': [],
                    'roles_permittedPerson': [], 'roles_owner': [],
                    'skipped_roles': []}
        if restore_roles:
            for org in data.get('organisations') or []:
                org = self._current_org_id(org)
                if org and org not in restored['organisations']:
                    restored['organisations'].append(org)
            exists = {}
            for key in ('roles', 'roles_permittedPerson', 'roles_owner'):
                for role in data.get(key) or []:
                    if role not in exists:
                        exists[role] = self.role_exists(role)
                    if exists[role]:
                        restored[key].append(role)
                    elif role not in restored['skipped_roles']:
                        restored['skipped_roles'].append(role)

        self.add_change_record(user_dn, ENABLE_ACCOUNT, {
            'email': data.get('email'),
            'membership_type': data.get('membership_type', {}),
            **restored,
        })

        result = self.conn.modify_s(
            user_dn,
            [
                (ldap.MOD_REPLACE, 'employeeType', 'enabled'),
                # (ldap.MOD_REPLACE, 'mail',
                #  email.encode('utf-8') or 'missing'),
            ]
        )
        assert result[:2] == (ldap.RES_MODIFY, [])

        # add the user back to the organisations and roles that it had
        membership_type = data.get('membership_type') or {}
        for org in restored['organisations']:
            self.add_to_org(org, [user_id])

        for role in restored['roles']:
            try:
                self.add_to_role(role, 'user', user_id,
                                 membership_type.get(role))
            except ValueError:  # role removed meanwhile
                self._skip_role(restored, 'roles', role)

        for role in restored['roles_permittedPerson']:
            try:
                self.add_permittedPerson(role, user_id)
            except ValueError:  # role removed meanwhile
                self._skip_role(restored, 'roles_permittedPerson', role)
            except ldap.TYPE_OR_VALUE_EXISTS:
                pass

        for role in restored['roles_owner']:
            self._restore_role_owner(role, user_dn)

        return restored

    @staticmethod
    def _skip_role(restored, key, role):
        restored[key] = [r for r in restored[key] if r != role]
        if role not in restored['skipped_roles']:
            restored['skipped_roles'].append(role)

    def _renamed_orgs(self):
        """ old organisation id -> current id, from the rename records """
        renamed = {}
        result = self.conn.search_s(
            self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
            filterstr='(objectClass=organizationGroup)',
            attrlist=('registeredAddress',))
        for dn, attr in result:
            value = attr.get('registeredAddress')
            if not value:
                continue
            try:
                records = json.loads(value[0])
            except ValueError:
                continue
            for rec in records:
                if rec.get('action') == RENAMED_ORGANISATION:
                    renamed[rec['data']['old_name']] = self._org_id(dn)
        return renamed

    def _current_org_id(self, org_id):
        """ org_id, or the id it was renamed to; None if it is gone """
        renamed = None
        seen = set()
        while org_id and org_id not in seen:
            if self.org_exists(org_id):
                return org_id
            seen.add(org_id)
            if renamed is None:
                renamed = self._renamed_orgs()
            org_id = renamed.get(org_id)
        return None

    def _restore_role_owner(self, role_id, user_dn):
        """ Add user_dn as owner of role_id only, not of its sub-roles """
        try:
            self._add_owner_dn_to_role_dn(self._role_dn(role_id), user_dn)
        except ldap.TYPE_OR_VALUE_EXISTS:
            return
        self.add_change_record(user_dn, ADDED_AS_ROLE_OWNER, {'role': role_id})

    @log_ldap_exceptions
    def delete_user(self, user_id):
        """
        Remove user from LDAP, altogether with references:
         - roles, organisations, owner/permittedPerson in roles

        This method should not be called, disable_user should be
        used instead.
        """
        assert self._bound, "call `perform_bind` before `delete_user`"
        organisations = self.user_organisations(user_id)
        for org in organisations:
            self.remove_from_org(self._org_id(org), [user_id])
        roles = self.list_member_roles("user", user_id)
        for role in roles:
            # it does when it deletes parent role first,
            # for a leaf role in the role tree
            try:
                self.remove_from_role(role, "user", user_id)
            except ValueError:
                continue
        roles_p = self.roles_permittedPerson(user_id)
        for role in roles_p:
            self.remove_permittedPerson(self._role_id(role), user_id)
        roles_owner = self.roles_owner(user_id)
        for role in roles_owner:
            self.remove_role_owner(self._role_id(role), user_id)

        log.info("Deleting user %r", user_id)
        result = self.conn.delete_s(self._user_dn(user_id))
        assert result[:2] == (ldap.RES_DELETE, [])

    @log_ldap_exceptions
    def create_org(self, org_id, org_info):
        """ Create a new organisation with attributes from `org_info` """
        assert self._bound, "call `perform_bind` before `create_org`"
        log.info("Creating organisation %r", org_id)
        assert type(org_id) is str
        for ch in org_id:
            assert ch in ascii_lowercase + '_'

        attrs = [
            ('cn', [org_id]),
            ('objectClass', [
                'top', 'groupOfUniqueNames', 'hierarchicalGroup',
                'organizationGroup', 'labeledURIObject'
            ]
            ),
            ('uniqueMember', ['']),
        ]

        for name, value in sorted(org_info.items()):
            if value == "":
                continue
            attrs.append(
                (self.org_schema[name], [value]))

        org_dn = self._org_dn(org_id)
        result = self.conn.add_s(org_dn, attrs)

        assert result[:2] == (ldap.RES_ADD, [])

        self.add_change_record(org_dn, CREATED_ORG, {})

    @log_ldap_exceptions
    def set_org_info(self, org_id, new_info):
        assert self._bound, "call `perform_bind` before `set_org_info`"
        log.info("Changing organisation information for %r to %r",
                 org_id, new_info)
        old_info = self.org_info(org_id)
        changes = tuple(self._org_info_diff(org_id, old_info, new_info))
        if not changes:
            return
        org_dn = self._org_dn(org_id)
        result = self.conn.modify_s(org_dn, changes)
        assert result[:2] == (ldap.RES_MODIFY, [])

        self.add_change_record(org_dn, EDITED_ORG, {})

    @log_ldap_exceptions
    def members_in_org(self, org_id):
        query_dn = self._org_dn(org_id)
        result = self.conn.search_s(query_dn, ldap.SCOPE_BASE,
                                    attrlist=('uniqueMember',))
        assert len(result) == 1
        dn, attr = result[0]
        return [self._user_id(d) for d in attr['uniqueMember'] if d]

    @log_ldap_exceptions
    def pending_members_in_org(self, org_id):
        query_dn = self._org_dn(org_id)
        result = self.conn.search_s(query_dn, ldap.SCOPE_BASE,
                                    attrlist=('pendingUniqueMember',))
        assert len(result) == 1
        dn, attr = result[0]
        return [self._user_id(d) for d in attr.get('pendingUniqueMember', [])
                if d]

    @log_ldap_exceptions
    def add_pending_to_org(self, org_id, user_id_list):
        assert self._bound, "call `perform_bind` before `add_to_org`"
        log.info("Adding users %r to organisation %r", user_id_list, org_id)
        org_dn = self._org_dn(org_id)
        # record this change in the user's log
        users = [(user_id, self._user_dn(user_id)) for user_id in user_id_list]
        for (user_id, user_dn) in users:
            self.add_change_record(user_dn, ADD_PENDING_TO_ORG,
                                   {'organisation': org_id})
            self.add_change_record(org_dn, ADDED_PENDING_MEMBER_TO_ORG,
                                   {'member': user_id})

        user_dn_list = [user_dn for (user_id, user_dn) in users]
        changes = ((ldap.MOD_ADD, 'pendingUniqueMember', user_dn_list), )

        result = self.conn.modify_s(org_dn, changes)
        assert result[:2] == (ldap.RES_MODIFY, [])

    @log_ldap_exceptions
    def remove_pending_from_org(self, org_id, user_id_list):
        assert self._bound, "call `perform_bind` before `remove_from_org`"
        log.info("Removing users %r from organisation %r",
                 user_id_list, org_id)

        # record this change in the user's log
        org_dn = self._org_dn(org_id)
        users = [(user_id, self._user_dn(user_id)) for user_id in user_id_list]
        for user_id, user_dn in users:
            self.add_change_record(user_dn, REMOVED_PENDING_FROM_ORG, {
                'organisation': org_id,
            })
            self.add_change_record(org_dn, REMOVED_PENDING_MEMBER_FROM_ORG,
                                   {'member': user_id})

        user_dn_list = [user_dn for (user_id, user_dn) in users]
        changes = ((ldap.MOD_DELETE, 'pendingUniqueMember', user_dn_list), )

        result = self.conn.modify_s(org_dn, changes)
        assert result[:2] == (ldap.RES_MODIFY, [])

    def org_exists(self, org_id):
        if not org_id:
            return None
        # return True if the org_id exists as a valid Organisation in LDAP
        try:
            query_dn = self._org_dn(org_id)
        except AssertionError:
            return False
        try:
            result = self.conn.search_s(query_dn, ldap.SCOPE_BASE)
        except ldap.NO_SUCH_OBJECT:
            return False
        except Exception:
            log.exception("Could not search for %s with org_dn", org_id,
                          query_dn)
            return False
        return bool(result)

    @log_ldap_exceptions
    def add_to_org(self, org_id, user_id_list):
        assert self._bound, "call `perform_bind` before `add_to_org`"
        log.info("Adding users %r to organisation %r", user_id_list, org_id)

        # record this change in the user's log
        users = [(user_id, str(self._user_dn(user_id)))
                 for user_id in user_id_list]

        for user_id, user_dn in users:
            # also add the org to the user's `o` property
            result = self.conn.modify_s(
                user_dn,
                ((ldap.MOD_ADD, 'o', [org_id]),))
            assert result[:2] == (ldap.RES_MODIFY, [])
            self.add_change_record(user_dn, ADD_TO_ORG,
                                   {'organisation': org_id})
            org_dn = self._org_dn(org_id)
            self.add_change_record(org_dn, ADDED_MEMBER_TO_ORG,
                                   {'member': user_id})

        org_changes = (
            (ldap.MOD_ADD, 'uniqueMember', [dn for uid, dn in users]),
        )

        if not self.members_in_org(org_id):
            # if the org was empty, we need to remove the placeholder value
            org_changes += ((ldap.MOD_DELETE, 'uniqueMember', ['']),)

        result = self.conn.modify_s(self._org_dn(org_id), org_changes)
        assert result[:2] == (ldap.RES_MODIFY, [])

    @log_ldap_exceptions
    def remove_from_org(self, org_id, user_id_list):
        assert self._bound, "call `perform_bind` before `remove_from_org`"
        log.info("Removing users %r from organisation %r",
                 user_id_list, org_id)
        users = [(user_id, self._user_dn(user_id)) for user_id in user_id_list]
        org_info = self.org_info(org_id)
        org_dn = self._org_dn(org_id)
        if not ('INVALID' in org_info['id'] or 'INEXISTENT' in org_info['id']):
            # record this change in the user's log
            org_members = self.members_in_org(org_id)

            user_dn_list = [user_dn for (user_id, user_dn) in users if
                            user_id in org_members]
            if user_dn_list:
                changes = ((ldap.MOD_DELETE, 'uniqueMember', user_dn_list), )

                # Check if any member remain, add placeholder value in
                # case there will be None
                if not (set(org_members) - set(user_id_list)):
                    changes = ((ldap.MOD_ADD, 'uniqueMember', ['']),) + changes

                try:
                    result = self.conn.modify_s(org_dn, changes)
                    assert result[:2] == (ldap.RES_MODIFY, [])
                except ldap.NO_SUCH_ATTRIBUTE as e:
                    if 'no such value' not in e.args[0]['info']:
                        raise

        for user_id, user_dn in users:
            # also remove the org from the user's `o` property
            try:
                result = self.conn.modify_s(
                    user_dn,
                    ((ldap.MOD_DELETE, 'o', [org_id]),))
                assert result[:2] == (ldap.RES_MODIFY, [])
            except ldap.NO_SUCH_ATTRIBUTE as e:
                if 'no such value' not in e.args[0]['info']:
                    raise
            self.add_change_record(user_dn, REMOVED_FROM_ORG, {
                'organisation': org_id,
            })
            self.add_change_record(org_dn, REMOVED_MEMBER_FROM_ORG,
                                   {'member': user_id})

    @log_ldap_exceptions
    def rename_org(self, org_id, new_org_id):
        assert self._bound, "call `perform_bind` before `rename_org`"
        log.info("Renaming organisation %r to %r", org_id, new_org_id)

        org_dn = self._org_dn(org_id)
        new_org_dn = self._org_dn(new_org_id)

        try:
            result = self.conn.rename_s(org_dn, new_org_dn.split(',')[0])
        except ldap.ALREADY_EXISTS:
            raise NameAlreadyExists("Organisation %r already exists" %
                                    new_org_id)
        assert result[:2] == (ldap.RES_MODRDN, [])

        try:
            fil = ldap.filter.filter_format('(uniqueMember=%s)', (org_dn,))
            result = self.conn.search_s(self._role_dn_suffix,
                                        ldap.SCOPE_SUBTREE,
                                        filterstr=fil, attrlist=())
            for role_dn, attr in result:
                mod_result = self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'uniqueMember', [org_dn]),
                    (ldap.MOD_ADD, 'uniqueMember', [new_org_dn]),
                ))
                assert mod_result[:2] == (ldap.RES_MODIFY, [])
        except Exception:
            msg = ("Error while updating references to organisation "
                   "from %r to %r" % (org_dn, new_org_dn))
            log.exception(msg)
            raise OrgRenameError(msg)

        # members keep the organisation id in their `o` attribute
        for user_id in self.members_in_org(new_org_id):
            user_dn = self._user_dn(user_id)
            try:
                self.conn.modify_s(user_dn, (
                    (ldap.MOD_DELETE, 'o', [org_id]),))
            except ldap.NO_SUCH_ATTRIBUTE:
                pass
            try:
                self.conn.modify_s(user_dn, (
                    (ldap.MOD_ADD, 'o', [new_org_id]),))
            except ldap.TYPE_OR_VALUE_EXISTS:
                pass

        self.add_change_record(new_org_dn,
                               RENAMED_ORGANISATION,
                               {'old_name': org_id})

    @log_ldap_exceptions
    def delete_org(self, org_id):
        """ Delete the organisation `org_id` """
        assert self._bound, "call `perform_bind` before `delete_org`"
        # first remove all members
        self.remove_from_org(org_id, self.members_in_org(org_id))
        log.info("Deleting organisation %r", org_id)
        result = self.conn.delete_s(self._org_dn(org_id))
        assert result[:2] == (ldap.RES_DELETE, [])

    @log_ldap_exceptions
    def create_role(self, role_id, description):
        """
        Create the specified role.
        """

        assert self._bound, "call `perform_bind` before `create_role`"
        log.info("Creating role %r", role_id)

        attrs = [
            ('cn', [role_id]),
            ('objectClass',
             ['top', 'role', 'organizationalUnit', 'mailListGroup']),
            ('ou', [role_id.split('-')[-1]]),
            ('uniqueMember', ['']),
        ]
        if description:
            attrs.append(('description', [description]))

        role_dn = self._role_dn(role_id)

        try:
            result = self.conn.add_s(role_dn, attrs)
        except ldap.NO_SUCH_OBJECT:
            raise ValueError("Parent DN missing (trying to create %r)"
                             % role_dn)
        except ldap.ALREADY_EXISTS:
            raise ValueError("DN already exists (trying to create %r)"
                             % role_dn)

        assert result[:2] == (ldap.RES_ADD, [])

    def merge_roles(self, role_source, role_destination):
        subroles = sorted(self._sub_roles(role_source))

        # 1. create new role at the proper location
        # 2. copy the properties from the old role
        # 3. delete the old role (reversed direction)

        blacklist = ['objectClass', 'description', 'cn', 'ou']
        for subrole_dn in subroles:
            subrole_id = self._role_id(subrole_dn)
            if subrole_id is None:
                continue
            dn, role_info = self.conn.search_s(subrole_dn, ldap.SCOPE_BASE)[0]
            description = role_info['description']

            new_role_id = subrole_id.replace(role_source,
                                                 role_destination)

            try:
                self.create_role(new_role_id, description[0])
            except ValueError:  # might already exist
                pass

            role_dn = self._role_dn(new_role_id)

            dn, attrs = self.conn.search_s(role_dn, ldap.SCOPE_BASE)[0]

            for k, v in role_info.items():
                if k in blacklist:
                    continue

                if k in attrs:
                    diff = list(set(v).difference(set(attrs[k])))
                else:
                    diff = v

                if diff:
                    self.conn.modify_s(role_dn, (
                        (ldap.MOD_ADD, k, diff),
                    ))

        for subrole in reversed(subroles):
            self.delete_role(self._role_id(subrole))

    def prefill_roles_from(self, role_destination, role_source):
        subroles = sorted(self._sub_roles(role_source))

        # 1. create new role at the proper location
        # 2. copy the properties from the old role

        blacklist = ['objectClass', 'description', 'cn', 'ou']
        for subrole_dn in subroles:
            subrole_id = self._role_id(subrole_dn)
            if subrole_id is None:
                continue
            dn, role_info = self.conn.search_s(subrole_dn, ldap.SCOPE_BASE)[0]
            description = role_info['description']

            new_role_id = "-".join(
                role_destination.split('-') +
                subrole_id.split('-')[len(role_destination.split('-')):]
            ).lower()

            try:
                self.create_role(new_role_id, description[0])
            except ValueError:  # might already exist
                pass

            role_dn = self._role_dn(new_role_id)

            dn, attrs = self.conn.search_s(role_dn, ldap.SCOPE_BASE)[0]

            for k, v in role_info.items():
                if k in blacklist:
                    continue

                if k in attrs:
                    diff = list(set(v).difference(set(attrs[k])))
                else:
                    diff = v

                if diff:
                    self.conn.modify_s(role_dn, (
                        (ldap.MOD_ADD, k, diff),
                    ))

    @log_ldap_exceptions
    def rename_role(self, role_id, new_role_id):
        assert self._bound, "call `perform_bind` before `rename_role`"
        log.info("Renaming role %r to %r", role_id, new_role_id)

        role_dn = self._role_dn(role_id)
        new_role_dn = self._role_dn(new_role_id)

        try:
            result = self.conn.rename_s(role_dn, new_role_dn.split(',')[0])
        except ldap.ALREADY_EXISTS:
            raise NameAlreadyExists("Role %r already exists" %
                                    new_role_id)
        assert result[:2] == (ldap.RES_MODRDN, [])

        try:
            fil = ldap.filter.filter_format('(uniqueMember=%s)', (role_dn,))
            result = self.conn.search_s(self._role_dn_suffix,
                                        ldap.SCOPE_SUBTREE,
                                        filterstr=fil, attrlist=())
            for role_dn, attr in result:
                mod_result = self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'uniqueMember', [role_dn]),
                    (ldap.MOD_ADD, 'uniqueMember', [new_role_dn]),
                ))
                assert mod_result[:2] == (ldap.RES_MODIFY, [])
        except Exception:
            msg = ("Error while updating references to role "
                   "from %r to %r" % (role_dn, new_role_dn))
            log.exception(msg)
            raise RoleRenameError(msg)

    @log_ldap_exceptions
    def set_role_description(self, role_id, description):
        """
        Sets role description (or name) to `description`
        `description` must be a string

        """
        assert self._bound, "call `perform_bind` before `set_role_description`"
        log.info("Set description %r for role %r", description, role_id)
        role_dn = self._role_dn(role_id)
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'description', [description]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'description', [description]),
            ))

    @log_ldap_exceptions
    def set_role_status(self, role_id, role_status):
        """
        Sets role postOfficeBox (or name) to `role_status`
        `role_status` must be a string
        If role_status is empty, deletes the attribute

        """
        assert self._bound, "call `perform_bind` before `set_role_status`"
        log.info("Set postOfficeBox %r for role %r", role_status, role_id)
        role_dn = self._role_dn(role_id)

        if role_status == '':
            # Delete the attribute when empty (corresponds to "-" option in UI)
            try:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'postOfficeBox', []),
                ))
            except ldap.NO_SUCH_ATTRIBUTE:
                pass  # Attribute already doesn't exist
        else:
            try:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_REPLACE, 'postOfficeBox', [role_status]),
                ))
            except ldap.NO_SUCH_ATTRIBUTE:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_ADD, 'postOfficeBox', [role_status]),
                ))

    @log_ldap_exceptions
    def set_role_address(self, role_id, address):
        """
        Sets role postalAddress (or description) to `address`
        `address` must be a string

        """
        assert self._bound, "call `perform_bind` before `set_role_address`"
        log.info("Set info %r for role %r", address, role_id)
        role_dn = self._role_dn(role_id)
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'postalAddress', [address]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'postalAddress', [address]),
            ))

    @log_ldap_exceptions
    def set_role_extended_management(self, role_id, is_extended):
        """ Set the extended management flag for this role
        """
        assert self._bound, "call `perform_bind` before `set_role_description`"
        log.info("Setting extended management description %r for role %r",
                 is_extended, role_id)

        role_dn = self._role_dn(role_id)
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'businessCategory', [str(is_extended)]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'businessCategory', [str(is_extended)]),
            ))

    def _sub_roles(self, role_id):
        role_dn = self._role_dn(role_id)
        result = self.conn.search_s(
            role_dn, ldap.SCOPE_SUBTREE,
            filterstr='(objectClass=role)',
            attrlist=())

        sub_roles = []
        for dn, attr in result:
            sub_roles.append(dn)
        sub_roles.sort()
        sub_roles.reverse()

        return sub_roles

    def is_subrole(self, subrole_id, role_id):
        return subrole_id.startswith(role_id)

    @log_ldap_exceptions
    def delete_role(self, role_id):
        assert self._bound, "call `perform_bind` before `delete_role`"
        for dn in self._sub_roles(role_id):
            log.info("Deleting role %r", role_id)
            result = self.conn.delete_s(dn)
            assert result[:2] == (ldap.RES_DELETE, [])

    @log_ldap_exceptions
    def activate_role(self, role_id):
        assert self._bound, "call `perform_bind` before `activate_role`"
        log.info("Activate role %r", role_id)
        role_dn = self._role_dn(role_id)
        value = "deactivated:false"
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'l', [value]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'l', [value]),
            ))

    @log_ldap_exceptions
    def deactivate_role(self, role_id):
        assert self._bound, "call `perform_bind` before `deactivate_role`"
        log.info("Deactivate role %r", role_id)
        role_dn = self._role_dn(role_id)
        value = "deactivated:true"
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'l', [value]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'l', [value]),
            ))

    def raw_ldap_search(self, *args, **kwargs):
        return self.conn.search_s(*args, **kwargs)

    @log_ldap_exceptions
    def search_user_by_email(self, email, no_disabled=False):
        disabled_filter = no_disabled and "(!(employeeType=*disabled*))" or ''
        email = split_to_list(email)

        result = []
        for mail in email:
            query = mail
            pattern = '(&(objectClass=person){0}(mail=%s))'.format(
                disabled_filter)
            query_filter = ldap.filter.filter_format(pattern, (query,))

            result.extend(
                self.conn.search_s(self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                                   filterstr=query_filter))

        return [self._unpack_user_info(dn, attr) for (dn, attr) in result]

    @log_ldap_exceptions
    def search_users_by_uid(self, uids):
        """Return all users matching any of the uids"""
        lookup_filters = [ACCEPTED_SEARCH_FIELDS['uid']
                          ['ldap_filter']] * len(uids)
        query_arguments = list(uids)

        pattern = '(&(objectClass=person)(|%s))' % ''.join(lookup_filters)
        query_filter = ldap.filter.filter_format(
            pattern, tuple(query_arguments))
        result = self.conn.search_s(self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter)

        return [self._unpack_user_info(dn, attr) for (dn, attr) in result]

    @log_ldap_exceptions
    def search_user(self, name, lookup=['all'], no_disabled=False):
        """ Search for a user in several fields

        no_disabled: if True, will not return users that are disabled
        """
        query = name.lower()
        lookup_filters = []
        query_arguments = []

        if lookup and 'all' not in lookup:
            for field in lookup:
                if field in ACCEPTED_SEARCH_FIELDS.keys():
                    lookup_filters.append(
                        ACCEPTED_SEARCH_FIELDS[field]['ldap_filter'])
                    query_arguments.append(query)
        else:
            for field in ACCEPTED_SEARCH_FIELDS:
                lookup_filters.append(
                    ACCEPTED_SEARCH_FIELDS[field]['ldap_filter'])
                query_arguments.append(query)

        disabled_filter = no_disabled and "(!(employeeType=*disabled*))" or ''

        pattern = '(&(objectClass=person)%s(|%s))' % \
            (disabled_filter, ''.join(lookup_filters), )

        query_filter = ldap.filter.filter_format(
            pattern, tuple(query_arguments))
        result = self.conn.search_s(self._user_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter)

        return [self._unpack_user_info(dn, attr) for (dn, attr) in result]

    @log_ldap_exceptions
    def search_org(self, name):
        query = name.lower()
        pattern = '(&(objectClass=organizationGroup)(|(cn=*%s*)(o=*%s*)))'
        query_filter = ldap.filter.filter_format(pattern, (query, query))

        result = self.conn.search_s(self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter)

        return [self._unpack_org_info(dn, attr) for (dn, attr) in result]

    def _member_dn(self, member_type, member_id):
        if member_type == 'user':
            return self._user_dn(member_id)
        elif member_type == 'org':
            return self._org_dn(member_id)
        else:
            raise ValueError('unknown member type %r' % member_type)

    def _add_member_dn_to_single_role_dn(self, role_dn, member_dn):
        log.info("Adding uniqueMember %r to %r", member_dn, role_dn)

        result = self.conn.modify_s(role_dn, (
            (ldap.MOD_ADD, 'uniqueMember', [member_dn]),
        ))

        try:
            result = self.conn.modify_s(role_dn, (
                (ldap.MOD_DELETE, 'uniqueMember', ['']),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            pass  # so the group was not empty. that's fine.
        else:
            assert result[:2] == (ldap.RES_MODIFY, [])
            log.info("Removed placeholder uniqueMember from %r", role_dn)

    def _add_member_dn_to_role_dn(self, role_dn, member_dn):
        result = self.conn.search_s(member_dn, ldap.SCOPE_BASE, attrlist=())
        if len(result) < 1:
            raise ValueError("DN not found: %r" % member_dn)

        result = self.conn.search_s(role_dn, ldap.SCOPE_BASE, attrlist=())
        if len(result) < 1:
            raise ValueError("DN not found: %r" % role_dn)

        roles = []
        while role_dn.endswith(',' + self._role_dn_suffix):
            try:
                self._add_member_dn_to_single_role_dn(role_dn, member_dn)
            except ldap.TYPE_OR_VALUE_EXISTS:
                # the user is already a member here; we can stop.
                break
            roles.append(role_dn)
            role_dn = role_dn.split(',', 1)[1]  # go up a level

        roles.reverse()
        return roles

    @log_ldap_exceptions
    def add_to_role(self, role_id, member_type, member_id, membership_type=None):
        assert self._bound, "call `perform_bind` before `add_to_role`"
        if membership_type:
            log.info("Adding %r member %r to role %r (%s)",
                     member_type, member_id, role_id, membership_type)
        else:
            log.info("Adding %r member %r to role %r",
                     member_type, member_id, role_id)
        member_dn = self._member_dn(member_type, member_id)
        role_dn = self._role_dn(role_id)

        role_dn_list = self._add_member_dn_to_role_dn(role_dn, member_dn)
        self.set_membership_type(role_id, member_id, membership_type)
        roles = list(map(self._role_id, role_dn_list))
        user_dn = self._user_dn(member_id)
        for r_id in roles:
            change_data = {
                'role': r_id,
                'member_type': member_type,
            }
            if membership_type and (r_id == role_id):
                change_data['membership_type'] = membership_type
            self.add_change_record(user_dn, ADDED_TO_ROLE, change_data)
        return roles

    def _encode_membership_type(self, role_id, mt):
        encoded = base64.b64encode("{}:{}".format(role_id, mt).encode()).decode()
        return "MT:{}".format(encoded)

    @log_ldap_exceptions
    def set_membership_type(self, role_id, user_id, membership_type):
        assert self._bound, "call `perform_bind` before `set_membership_type`"
        user_info = self.user_info(user_id)
        old_user_mt: dict = user_info['membership_type']  # pyright: ignore[reportAssignmentType]

        if membership_type is None and old_user_mt.get(role_id):
            log.info(
                "Removing membership type for %r on role %r",
                user_id, role_id,
            )
        elif membership_type:
            log.info(
                "Setting %r membership type for %r on role %r",
                membership_type, user_id, role_id,
            )

        user_dn = self._user_dn(user_id)
        user_mt = deepcopy(old_user_mt)
        user_mt[role_id] = membership_type
        new_mt = [
            self._encode_membership_type(r_id, mt)
            for r_id, mt
            in user_mt.items()
            if mt
        ]
        try:
            self.conn.modify_s(user_dn, (
                (ldap.MOD_REPLACE, LDAP_USER_SCHEMA['membershipType'], new_mt),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(user_dn, (
                (ldap.MOD_ADD, LDAP_USER_SCHEMA['membershipType'], new_mt),
            ))
        return old_user_mt.get(role_id), user_mt.get(role_id)

    @log_ldap_exceptions
    def edit_membership_type(self, role_id, user_id, membership_type):
        old_mt, new_mt = self.set_membership_type(role_id, user_id, membership_type)
        user_dn = self._user_dn(user_id)
        if old_mt != new_mt:
            change_data = {
                'role': role_id,
                'member_type': 'user',
                'old_membership_type': old_mt,
                'new_membership_type': new_mt,
            }
            self.add_change_record(user_dn, EDITED_ROLE_MEMBERSHIP_TYPE, data=change_data)

    def mail_group_info(self, role_id):
        """ Returns:
        * list of user_id-s that are owners of given role_id
        * list of user_id-s that are permittedPerson, if any
        * permittedPerson-s, if any
        Output: {'owner': [..], 'permittedPerson': [..],
                 'permittedSender': [..]}
        """
        role_info = self.role_info(role_id)
        owner = list(map(self._user_id, role_info['owner']))
        permitted_person = list(map(self._user_id, role_info['permittedPerson']))
        return {
            'owner': owner, 'permittedSender': role_info['permittedSender'],
            'permittedPerson': permitted_person}

    @log_ldap_exceptions
    def _add_owner_dn_to_role_dn(self, role_dn, user_dn):
        """Add owner_dn to single role_dn"""
        log.info("Adding owner %r to %r", user_dn, role_dn)
        self.conn.modify_s(role_dn, (
            (ldap.MOD_ADD, 'owner', [user_dn]),
        ))

    @log_ldap_exceptions
    def add_role_owner(self, role_id, user_id):
        """Add user_id as owner to role_id and sub-roles, return roles' ids"""
        query_dn = self._role_dn(role_id)
        user_dn = self._user_dn(user_id)
        filter_tmpl = '(&(objectClass=role)(owner=%s))'
        filter_str = ldap.filter.filter_format(filter_tmpl, (user_dn,))
        result_existing = self.conn.search_s(query_dn, ldap.SCOPE_SUBTREE,
                                             filterstr=filter_str, attrlist=())
        existing = [x[0] for x in result_existing]
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_SUBTREE,
            filterstr='(objectClass=role)',
            attrlist=())
        updated = []
        for role_dn, attr in result:
            if role_dn not in existing:
                self._add_owner_dn_to_role_dn(role_dn, user_dn)
                updated.append(self._role_id(role_dn))

        for role_id in updated:
            self.add_change_record(user_dn, ADDED_AS_ROLE_OWNER,
                                   {'role': role_id})
        return updated

    @log_ldap_exceptions
    def _remove_owner_dn_from_role_dn(self, role_dn, user_dn):
        """Remove user_dn as owner for role_dn.

        Does not check user_dn for existence (useful for garbage cleanup)

        """
        log.info("Removing owner %r from %r", user_dn, role_dn)
        self.conn.modify_s(role_dn, (
            (ldap.MOD_DELETE, 'owner', [user_dn]),
        ))

    @log_ldap_exceptions
    def remove_role_owner(self, role_id, user_id):
        """Remove user_id from role_id and all sub-roles, return roles' ids"""
        query_dn = self._role_dn(role_id)
        user_dn = self._user_dn(user_id)
        filter_tmpl = '(&(objectClass=role)(owner=%s))'
        filter_str = ldap.filter.filter_format(filter_tmpl, (user_dn,))
        result_existing = self.conn.search_s(query_dn, ldap.SCOPE_SUBTREE,
                                             filterstr=filter_str, attrlist=())
        updated = []
        for role_dn, attr in result_existing:
            self._remove_owner_dn_from_role_dn(role_dn, user_dn)
            updated.append(self._role_id(role_dn))

        for role_id in updated:
            self.add_change_record(
                user_dn, REMOVED_AS_ROLE_OWNER, {'role': role_id})

        return updated

    @log_ldap_exceptions
    def add_permittedPerson(self, role_id, user_id):
        """ Adds `user_id` as permittedPerson for `role_id` """
        # user_info = self.user_info(user_id)
        # role_info = self.role_info(role_id)
        user_dn = self._user_dn(user_id)
        role_dn = self._role_dn(role_id)
        log.info("Adding permittedPerson %r for %r", user_dn, role_dn)

        result = self.conn.search_s(role_dn, ldap.SCOPE_BASE, attrlist=())
        if len(result) < 1:
            raise ValueError("DN not found: %r" % role_dn)

        self.conn.modify_s(role_dn, (
            (ldap.MOD_ADD, 'permittedPerson', [user_dn]),
        ))

        self.add_change_record(user_dn, ADDED_AS_PERMITTED_PERSON,
                               {'role': role_id})

    @log_ldap_exceptions
    def add_permittedSender(self, role_id, sender):
        """ Adds `sender` token to permittedSender for `role_id` """
        if not VALID_PERMITTEDSENDER(sender):
            raise InvalidPermittedSender(
                "Invalid value for sender: %r" % sender)

        # TODO: validate `sender` token
        role_dn = self._role_dn(role_id)

        result = self.conn.search_s(role_dn, ldap.SCOPE_BASE, attrlist=())
        if len(result) < 1:
            raise ValueError("DN not found: %r" % role_dn)

        log.info("Adding permittedSender %r for %r", sender, role_dn)

        self.conn.modify_s(role_dn, (
            (ldap.MOD_ADD, 'permittedSender', [sender]),
        ))

    @log_ldap_exceptions
    def remove_permittedPerson(self, role_id, user_id):
        """ Removes `user_id` from permittedPerson list in `role_id` """
        # role_info = self.role_info(role_id)
        user_dn = self._user_dn(user_id)
        role_dn = self._role_dn(role_id)
        log.info("Removing permittedPerson %r for %r", user_dn, role_dn)

        self.conn.modify_s(role_dn, (
            (ldap.MOD_DELETE, 'permittedPerson', [user_dn]),
        ))

        self.add_change_record(user_dn, REMOVED_AS_PERMITTED_PERSON,
                               {'role': role_id})

    @log_ldap_exceptions
    def remove_permittedSender(self, role_id, sender):
        """ Remove `sender` token from permittedSender in `role_id` """
        # role_info = self.role_info(role_id)
        role_dn = self._role_dn(role_id)
        log.info("Removing permittedSender %r for %r", sender, role_dn)

        self.conn.modify_s(role_dn, (
            (ldap.MOD_DELETE, 'permittedSender', [sender]),
        ))

    @log_ldap_exceptions
    def set_role_leader(self, role_id, user_id):
        """ Set user_id (member of role_id) as leader """
        role_dn = self._role_dn(role_id)
        # user_info = self.user_info(user_id)
        user_dn = self._user_dn(user_id)
        members = self.members_in_role(role_id)
        if user_id not in members['users']:
            raise ValueError("%s user id must be a member of %s",
                             user_id, role_id)
        log.info("Setting %r as leader for %r", user_dn, role_dn)
        try:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_REPLACE, 'leaderMember', [user_dn]),
            ))
        except ldap.NO_SUCH_ATTRIBUTE:
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'leaderMember', [user_dn]),
            ))
        finally:
            self.add_change_record(user_dn, SET_AS_ROLE_LEADER,
                                   {'role': role_id})
            role_info = self.role_info(role_id)
            if user_dn in role_info['alternateLeader']:
                log.info("Removing %r as alternate for %r", user_dn, role_dn)
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'alternateLeader', [user_dn]),
                ))
                user_id = self._user_id(user_dn)

                self.add_change_record(
                    user_dn,
                    UNSET_AS_ALTERNATE_ROLE_LEADER, {'role': role_id})

    @log_ldap_exceptions
    def unset_role_leader(self, role_id, user_id):
        """ Removes role leader """
        role_dn = self._role_dn(role_id)
        user_dn = self._user_dn(user_id)
        log.info("Removing %r as leader for %r", user_dn, role_dn)
        self.conn.modify_s(role_dn, (
            (ldap.MOD_DELETE, 'leaderMember', [user_dn]),
        ))
        self.add_change_record(user_dn, UNSET_AS_ROLE_LEADER,
                               {'role': role_id})

    @log_ldap_exceptions
    def set_role_alternates(self, role_id, user_ids):
        """ Set user_ids list as alternate leaders for role_id """
        role_dn = self._role_dn(role_id)
        role_info = self.role_info(role_id)
        user_dns = list(map(self._user_dn, user_ids))
        existing = role_info['alternateLeader']
        to_add = list(set(user_dns) - set(existing))
        to_remove = list(set(existing) - set(user_dns))
        members = list(map(self._user_dn, self.members_in_role(role_id)['users']))
        if set(to_add) - set(members):
            raise ValueError(
                "%r user ids must all be members of %s",
                map(self._user_id, set(to_add) - set(members)), role_id)
        if role_info['leaderMember']:
            if role_info['leaderMember'][0] in to_add:
                user_dn = role_info['leaderMember'][0]
                try:
                    self.conn.modify_s(role_dn, (
                        (ldap.MOD_DELETE, 'alternateLeader', [user_dn]),
                    ))
                except Exception:
                    log.info("Cannot unset %r as leader for %r",
                             user_dn, role_dn)
                else:
                    self.conn.modify_s(role_dn, (
                        (ldap.MOD_ADD, 'alternateLeader', [user_dn]),
                    ))
                    self.add_change_record(
                        user_dn,
                        SET_AS_ALTERNATE_ROLE_LEADER, {'role': role_id})
                to_add.remove(role_info['leaderMember'][0])
        for user_dn in to_add:
            log.info("Adding %r as alternate for %r", user_dn, role_dn)
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'alternateLeader', [user_dn]),
            ))
            self.add_change_record(user_dn, SET_AS_ALTERNATE_ROLE_LEADER,
                                   {'role': role_id})
        for user_dn in to_remove:
            log.info("Removing %r as alternate for %r", user_dn, role_dn)
            self.conn.modify_s(role_dn, (
                (ldap.MOD_DELETE, 'alternateLeader', [user_dn]),
            ))
            self.add_change_record(
                user_dn,
                UNSET_AS_ALTERNATE_ROLE_LEADER, {'role': role_id})

    def _sub_roles_with_member(self, role_dn, member_dn):
        """
        Includes role_dn in result, searches all subroles recursively
        (scope: subtree)
        Example usage::
            # x = ag._sub_roles_with_member(ag._role_dn('a-b'),
            # ...                           ag._user_dn('user_in_c'))
            # list(x)
            ['ou=a-b,ou=a,ou=DATA,ou=america,o=IRCroles,dc=CIRCA,dc=local',
             'ou=a-b-c,ou=a-b,ou=a,ou=DATA,ou=america,o=IRCroles,dc=CIRCA,'
             'dc=local']

        """
        filter_tmpl = '(&(objectClass=role)(uniqueMember=%s))'
        filterstr = ldap.filter.filter_format(filter_tmpl, (member_dn,))
        result = self.conn.search_s(role_dn, ldap.SCOPE_SUBTREE,
                                    filterstr=filterstr, attrlist=())
        for dn, attr in result:
            yield dn

    def _imediate_sub_roles_with_member(self, role_dn, member_dn):
        """
        Does not include role_dn in result, searches imediate
        (directly connected) subroles (scope: onelevel)
        """
        # Example usage::
        #     >>> x = ag._imediate_sub_roles_with_member(ag._role_dn('a-b'),
        #     ...         ag._user_dn('user_in_d'))
        #     >>> list(x)
        #     ['dn=a-b-c,dn=a-b,dn=a,ou=DATA,ou=america,o=IRCroles,dc=CIRCA,'
        #      'dc=local']

        filter_tmpl = '(&(objectClass=role)(uniqueMember=%s))'
        filterstr = ldap.filter.filter_format(filter_tmpl, (member_dn,))
        result = self.conn.search_s(role_dn, ldap.SCOPE_ONELEVEL,
                                    filterstr=filterstr, attrlist=())
        for dn, attr in result:
            yield dn

    def _remove_member_dn_from_single_role_dn(self, role_dn, member_dn):
        """ remove a single member from a single role """
        log.info("Removing uniqueMember %r from %r", member_dn, role_dn)

        def _remove():
            try:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'uniqueMember', [member_dn]),
                ))
            except ldap.NO_SUCH_ATTRIBUTE:
                pass  # most likely caused by inexisting organisations
            try:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'leaderMember', [member_dn]),
                ))
            except Exception:
                pass  # not a leader
            try:
                self.conn.modify_s(role_dn, (
                    (ldap.MOD_DELETE, 'alternateLeader', [member_dn]),
                ))
            except Exception:
                pass  # not an alternate

        def _add_placeholder():
            self.conn.modify_s(role_dn, (
                (ldap.MOD_ADD, 'uniqueMember', ['']),
            ))

        try:
            _remove()
        except ldap.OBJECT_CLASS_VIOLATION:
            log.info("Adding placeholder uniqueMember for %r", role_dn)
            _add_placeholder()
            _remove()

    def _remove_member_dn_from_role_dn(self, role_dn, member_dn):
        """
        We need to remove user from:
        * role_dn
        * all sub-roles of role_dn
        * all ancestor roles of role_dn that do not have onelevel sub-roles
          with the user as member

        """
        try:
            result = self.conn.search_s(
                member_dn, ldap.SCOPE_BASE, attrlist=())
            if len(result) < 1:
                raise ValueError("DN not found: %r" % member_dn)
        except ldap.NO_SUCH_OBJECT:
            log.info("User %s no longer in LDAP database. "
                     "The application will still try to remove it from the "
                     "specified role %s" % (member_dn, role_dn))

        result = self.conn.search_s(role_dn, ldap.SCOPE_BASE, attrlist=())
        if len(result) < 1:
            raise ValueError("DN not found: %r" % role_dn)

        roles = list(self._sub_roles_with_member(role_dn, member_dn))
        if not roles:
            raise ValueError("DN %r is not a member of %r" %
                             (member_dn, role_dn))
        roles.sort()
        roles.reverse()
        # remove from role_dn and sub-roles
        for sub_role_dn in roles:
            self._remove_member_dn_from_single_role_dn(sub_role_dn, member_dn)

        # remove from "orphan" ancestors (actually ancestors without kids)
        ancestors = list(self._ancestor_roles_dn(role_dn))[1:]
        anc_roles = []
        for rdn in ancestors:
            sublevel = self._imediate_sub_roles_with_member(rdn, member_dn)
            if not list(sublevel):
                self._remove_member_dn_from_single_role_dn(rdn, member_dn)
                anc_roles.append(rdn)
        anc_roles.sort(reverse=True)

        return list(set(roles + anc_roles))

    @log_ldap_exceptions
    def remove_from_role(self, role_id, member_type, member_id):
        """
        Remove a role member. We must remove the member from any sub-roles too
        and from ancestor roles that do not have sub-roles containing
        member_id.

        Since we use the `role` and `uniqueMember` classes, we
        need to do some juggling with a blank placeholder member:
          * step 1: try to add '' as member, so the role is never empty
          * step 2: remove our member as requested
          * step 3: try to remove member '' (added above). this will only
            succeed if the role is not empty.

        """
        assert self._bound, "call `perform_bind` before `remove_from_role`"
        log.info("Removing %r member %r from role %r",
                 member_type, member_id, role_id)

        member_dn = self._member_dn(member_type, member_id)
        role_dn = self._role_dn(role_id)

        role_dn_list = self._remove_member_dn_from_role_dn(role_dn, member_dn)
        roles = sorted(r for x in role_dn_list if (r := self._role_id(x)) is not None)

        for r in roles:
            old_mt, _ = self.set_membership_type(r, member_id, None)
            self.add_change_record(member_dn, REMOVED_FROM_ROLE,
                                   {'role': r, 'member_type': member_type, 'membership_type': old_mt})
        return list(map(self._role_id, role_dn_list))

    @log_ldap_exceptions
    def list_member_roles(self, member_type, member_id):
        """
        List the role IDs where this user/organisation is a member.
        """

        member_dn = self._member_dn(member_type, member_id)
        return [self._role_id(role_dn) for role_dn in
                self._sub_roles_with_member(self._role_dn(None), member_dn)]

    @log_ldap_exceptions
    def member_roles_info(self, member_type, member_id, attrlist=()):
        """
        Returns roles of member, but supplied with attrlist information,
        useful when rendering in views with extra info like 'description'

        """
        member_dn = self._member_dn(member_type, member_id)
        role_dn = self._role_dn(None)
        filter_tmpl = '(&(objectClass=role)(uniqueMember=%s))'
        filterstr = ldap.filter.filter_format(filter_tmpl, (member_dn,))
        results = self.conn.search_s(role_dn, ldap.SCOPE_SUBTREE,
                                     filterstr=filterstr, attrlist=attrlist)
        for role_dn, attrs in results:
            yield (self._role_id(role_dn), attrs)

    def _search_user_in_orgs(self, user_id):
        user_dn = self._user_dn(user_id)
        query_filter = ldap.filter.filter_format(
            '(&(objectClass=organizationGroup)(uniqueMember=%s))', (user_dn,))

        result = self.conn.search_s(self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter, attrlist=())
        return [self._org_id(dn) for dn, attr in result]

    def orgs_for_user(self, user_id):
        user_dn = self._user_dn(user_id)
        query_filter = ldap.filter.filter_format(
            '(&(objectClass=organizationGroup)(uniqueMember=%s))', (user_dn,))

        result = self.conn.search_s(self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
                                    filterstr=query_filter, attrlist=('o',))
        return [(self._org_id(dn), [self._to_str(o) for o in attr['o']])
                for dn, attr in result]

    @log_ldap_exceptions
    def all_organisations(self):
        result = self.conn.search_s(
            self._org_dn_suffix, ldap.SCOPE_ONELEVEL,
            filterstr='(objectClass=organizationGroup)',
            attrlist=('o', 'c', 'physicalDeliveryOfficeName'))

        return dict((self._org_id(dn),
                     {'name': self._to_str(attr.get('o', [""])[0]),
                      'name_native': self._to_str(attr.get('physicalDeliveryOfficeName',
                                              [""])[0]),
                      'country': self._to_str(
                      attr.get('c', ['be']   # needs to be set to int,
                               # otherwise org doesn't
                               # show up
                               )[0])})
                    for dn, attr in result)

    @log_ldap_exceptions
    def _all_roles_list(self, parent_role_id=None):
        """ Returns a flat list of the role_id of all roles.

        We're using the dequeu strategy of first-level lookups because of
        LDAP result size limitations
        """
        from collections import deque
        all_roles = []

        def child_roles(role_dn):
            return [x[0] for x in
                    self.conn.search_s(
                        role_dn,
                        ldap.SCOPE_ONELEVEL,
                        filterstr='(objectClass=role)',
                        attrlist=[])
                    ]

        if parent_role_id is not None:
            root = self._role_dn(parent_role_id)
        else:
            root = self._role_dn_suffix
        to_crawl = deque(child_roles(root))

        while to_crawl:
            current = to_crawl.popleft()
            all_roles.append(current)
            children = child_roles(current)
            to_crawl.extend(children)

        return all_roles

    @log_ldap_exceptions
    def all_roles(self, parent_role_id=None):
        """ Returns a list of all roles infos
        """
        _all = []
        for role_cn in self._all_roles_list(parent_role_id):
            role_info = self._role_info(role_cn)
            _all.append((role_cn, role_info))
        return _all

    @log_ldap_exceptions
    def set_user_picture(self, user_id, binary_data):
        """
        Sets `binary_data` (jpeg bytes) in jpegPhoto property of user
        Call with `binary_data` None for removing picture

        """
        user_dn = self._user_dn(user_id)

        if binary_data is None:
            try:
                self.conn.modify_s(user_dn, (
                    (ldap.MOD_DELETE, 'jpegPhoto', None),
                ))
            except ldap.NO_SUCH_ATTRIBUTE:
                pass
            except Exception:
                return False
            # Implicit:
            # succeded = True # so the group was not empty. that's fine.
            return True
        else:
            try:
                self.conn.modify_s(user_dn, (
                    (ldap.MOD_REPLACE, 'jpegPhoto', [binary_data]),
                ))
            except ldap.NO_SUCH_ATTRIBUTE:
                try:
                    self.conn.modify_s(user_dn, (
                        (ldap.MOD_ADD, 'jpegPhoto', [binary_data]),
                    ))
                except Exception:
                    return False
            return True

    @contextlib.contextmanager
    def new_action(self):
        self._v_action_id = generate_action_id()
        yield
        self._v_action_id = ''

    def get_profile_picture(self, user_id):
        """ Return jpegPhoto str attribute if exists, None otherwise """
        query_dn = self._user_dn(user_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_BASE,
            filterstr='(objectClass=organizationalPerson)',
            attrlist=('jpegPhoto', ))

        assert len(result) == 1
        dn, attr = result[0]
        assert dn == query_dn
        return attr.get('jpegPhoto', (None,))[0]

    def get_certificate(self, user_id):
        """ Return certificate binary (str) if exists, None otherwise """
        query_dn = self._user_dn(user_id)
        result = self.conn.search_s(
            query_dn, ldap.SCOPE_BASE,
            filterstr='(objectClass=organizationalPerson)',
            attrlist=('usercertificate;binary', ))

        assert len(result) == 1
        dn, attr = result[0]
        assert dn == query_dn
        return attr.get('usercertificate;binary', (None,))[0]

    def get_all_users_from_dump(self):
        """ Returns information about all users in LDAP server

        It uses the sqlite dump to achive this.
        """

        from zope.component import getUtility
        from naaya.ldapdump.interfaces import IDumpReader
        return getUtility(IDumpReader).get_dump()
