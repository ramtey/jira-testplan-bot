import Foundation

extension String {
    var trimmed: String {
        return trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var isValidEmail: Bool {
        return FieldValidator.validateEmail(self)
    }
}
